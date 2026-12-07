"""Business-facing CRM acquisition funnel, not an engineering-version report.

No write paths or authority changes. Candidate discoveries, CRM promotions and
mail delivery are different populations and are deliberately not summed.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter

import prospect_discovery_service as DISCOVERY
import qg03_development_readiness as READINESS
import prospect_conversion_priorities as NEXT
import prospect_official_category_enrichment as OFFICIAL_SUPPLY
import prospect_held_contact_cache_recovery as HELD_CONTACT_CACHE
import prospect_provider_evidence_recovery as PROVIDER_GAP
import acquisition_autonomy_audit as AUTONOMY_AUDIT
from db import get_conn

VERSION="lanjing-prospect-business-workbench-v2"

_REPLY_EVENT_TYPES={
    "客户回复","reply","inbound_reply","email_reply","whatsapp_reply",
    "询价","索样","要资料","技术交流","转介","拒绝",
}
_NON_REPLY_INTENTS={"自动回复","休假中","无关推销"}
_BUSINESS_REPLY_INTENTS={"询价","索样","要资料","技术交流","转介"}

_BLOCKER_NAMES={
    "identity":"企业主体不明确",
    "buyer":"未确认目标买家类型",
    "country":"国家/经营主体待核对",
    "contact":"缺可核验的官网业务渠道",
    "grade":"有业务相关性，缺具体产品/应用的正式证据",
    "research_exhausted":"官网研究次数已用尽，需独立新证据",
    "active_research":"等待自动研究完成",
}


def _classify(row,gate):
    status=str(row.get("discovery_status") or "")
    if status=="rejected":return "rejected","已排除"
    if status=="promoted_to_crm":return "promoted","已转入正式 CRM"
    if status=="on_hold":return "held","有界研究已暂停，等待新证据/到期复核"
    if not gate["identity_verified"]:return "identity","需要核实真实企业主体"
    if not gate["buyer_fit_evidence"]:return "buyer","需要证明是真实下游买家或分销商"
    if not gate["country_confirmed"]:return "country","国家主体未充分确认"
    if gate["auto_promotion_preflight"]:
        return "ready_guard","具备申请正式 CRM 资格的证据，仍须原有准入检查"
    if gate["category_approval_required"]:
        return "category_review","具有官网渠道和业务关联，缺具体牌号证据；需类别资格复核"
    if not gate["official_contacts"]:
        if gate["research_eligible"]:
            return "active_research","后台将继续官方渠道/应用研究"
        return "contact","缺官方渠道，需独立新证据"
    if gate["research_eligible"]:
        return "active_research","补齐官方证据后再判断业务资格"
    return "grade","还不能将类别业务关联当成具体型号采购"


def report(conn,*,now=None,compact=False,include_autonomy=True):
    now=now or dt.datetime.now()
    today=now.strftime("%Y-%m-%d")
    cutoff=(now-dt.timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
    prospects=[dict(r) for r in conn.execute(
        """SELECT * FROM prospect_candidates ORDER BY created_at DESC,id DESC""",
    )]
    states=Counter()
    gap_count=Counter()
    items=[]
    official=0
    commercially_fit=0
    active=0
    ready=0
    category=0
    today_new=0
    recent_new=0
    recent_promoted=0
    promoted=[]
    from prospect_promotion_repository import PromotionRepository
    all_cids=[str(p["id"]) for p in prospects if p.get("id")]
    shared_repo=PromotionRepository(conn).preload_promotion_candidates(all_cids).preload_crm_lookup()
    gate_by_id=READINESS.batch_candidates(conn,prospects,repository=shared_repo)
    for p in prospects:
        gate=gate_by_id[str(p["id"])]
        state,next_step=_classify(p,gate)
        states[state]+=1
        active+=p["discovery_status"] in {"discovered","qualified"}
        if gate["official_contacts"]:official+=1
        if gate["buyer_fit_evidence"] and gate["country_confirmed"] and gate["identity_verified"]:
            commercially_fit+=1
        if state=="ready_guard":ready+=1
        if state=="category_review":category+=1
        if str(p.get("created_at") or "").startswith(today):today_new+=1
        if str(p.get("created_at") or "")>=cutoff:recent_new+=1
        if state=="promoted" and str(p.get("updated_at") or "")>=cutoff:recent_promoted+=1
        if state=="promoted" and p.get("crm_customer_id"):
            promoted.append({
                "candidate_id":p["id"],"customer_id":p["crm_customer_id"],
                "name":p["company_name"],"country":p.get("country"),
            })
        if state not in {"promoted","rejected"}:
            if state=="held":
                if not gate["identity_verified"]:gap_count["identity"]+=1
                elif not gate["country_confirmed"]:gap_count["country"]+=1
                elif not gate["official_contacts"]:gap_count["contact"]+=1
                elif not gate["explicit_grade_codes"]:gap_count["grade"]+=1
                else:gap_count["research_exhausted"]+=1
            else:gap_count[state if state in _BLOCKER_NAMES else "active_research"]+=1
        if state not in {"rejected","promoted"}:
            items.append({
                "id":p["id"],"name":p["company_name"],"country":p.get("country"),
                "state":state,"state_text":next_step,
                "country_confirmed":gate["country_confirmed"],
                "official_contact":bool(gate["official_contacts"]),
                "research_attempts":int(p.get("contact_research_attempts") or 0),
                "research_limit":2,"review_due":p.get("next_contact_review_at"),
                "priority":int(p.get("review_priority") or 0),
                "newly_discovered":str(p.get("created_at") or "")>=cutoff,
            })
    stage_rank={"ready_guard":0,"category_review":1,"active_research":2,
                "contact":3,"country":4,"identity":5,"buyer":6,"grade":7,"held":8}
    items.sort(key=lambda x: (
        stage_rank.get(x["state"],99),-int(x["newly_discovered"]),
        -x["priority"],x["id"]
    ))
    mail={r["status"]:int(r["n"]) for r in conn.execute(
        "SELECT status,COUNT(*) n FROM email_outbox GROUP BY status"
    )}
    # Measure only customer IDs that were actually promoted by Discovery;
    # existing/imported customer sends must not inflate acquisition success.
    promotion_contacted=set()
    promotion_waiting=set()
    promotion_scheduled=set()
    promotion_replied=set()
    promotion_real_reply=set()
    promotion_business_reply=set()
    promotion_bounced=set()
    promotion_bounce_pending=set()
    category_draft_waiting=set()
    category_draft_sent=set()
    promoted_cids=list(dict.fromkeys(str(e["customer_id"]) for e in promoted if e.get("customer_id")))
    outbox_statuses_by_cid: dict[str, set[str]] = {cid: set() for cid in promoted_cids}
    customer_meta_by_cid: dict[str, dict] = {}
    events_by_cid: dict[str, list[dict]] = {cid: [] for cid in promoted_cids}
    if promoted_cids:
        chunk_size=400
        for i in range(0,len(promoted_cids),chunk_size):
            chunk=promoted_cids[i:i+chunk_size]
            marks=",".join(["?"]*len(chunk))
            params=tuple(chunk)
            for r in conn.execute(
                f"SELECT customer_id,status FROM email_outbox WHERE customer_id IN ({marks})",
                params,
            ).fetchall():
                outbox_statuses_by_cid.setdefault(str(r["customer_id"]),set()).add(r["status"])
            for r in conn.execute(
                f"SELECT id,notes,status FROM customers WHERE id IN ({marks})",
                params,
            ).fetchall():
                customer_meta_by_cid[str(r["id"])]=dict(r)
            for r in conn.execute(
                "SELECT customer_id,direction,event_type,intent,channel,occurred_at_bj "
                f"FROM events WHERE customer_id IN ({marks}) "
                "ORDER BY COALESCE(occurred_at_bj,''),id",
                params,
            ).fetchall():
                d=dict(r)
                events_by_cid.setdefault(str(d["customer_id"]),[]).append(d)
    for entry in promoted:
        cid=entry["customer_id"]
        statuses=outbox_statuses_by_cid.get(str(cid),set())
        if "sent" in statuses or "sent_archive_failed" in statuses:
            promotion_contacted.add(cid)
        if "awaiting_approval" in statuses:promotion_waiting.add(cid)
        customer=customer_meta_by_cid.get(str(cid))
        if customer and "人工类别适配入库" in str(customer.get("notes") or ""):
            if "awaiting_approval" in statuses:category_draft_waiting.add(cid)
            if "sent" in statuses or "sent_archive_failed" in statuses:category_draft_sent.add(cid)
        if "scheduled" in statuses:promotion_scheduled.add(cid)
        if customer and customer.get("status")=="已回复":
            promotion_replied.add(cid)
        # A sent outbox row proves an outbound attempt, not delivery. Real
        # conversion feedback comes from canonical inbound CRM events; the
        # current customer status alone can miss a reply after it advances to
        # quotation/sample stages, while a bounced sent row is not successful
        # contact. Keep this entirely read-only.
        customer_events=events_by_cid.get(str(cid),[])
        reply_events=[
            e for e in customer_events
            if str(e.get("direction") or "").lower() in {"in","inbound"}
            and str(e.get("event_type") or "").strip() in _REPLY_EVENT_TYPES
            and str(e.get("intent") or "").strip() not in _NON_REPLY_INTENTS
        ]
        business_events=[
            e for e in reply_events
            if str(e.get("intent") or "").strip() in _BUSINESS_REPLY_INTENTS
            or str(e.get("event_type") or "").strip() in _BUSINESS_REPLY_INTENTS
        ]
        bounce_events=[
            e for e in customer_events
            if str(e.get("direction") or "").lower() in {"in","inbound"}
            and str(e.get("event_type") or "").strip()=="退信"
            and str(e.get("channel") or "").lower()=="email"
        ]
        outbound_email_events=[
            e for e in customer_events
            if str(e.get("direction") or "").lower() in {"out","outbound"}
            and str(e.get("event_type") or "").strip() not in {"","准备","退信"}
            and str(e.get("channel") or "").lower()=="email"
        ]
        latest_bounce=max(
            (str(e.get("occurred_at_bj") or "") for e in bounce_events),default=""
        )
        latest_outbound=max(
            (str(e.get("occurred_at_bj") or "") for e in outbound_email_events),default=""
        )
        has_reply=bool(reply_events)
        has_business_reply=bool(business_events)
        has_bounce=bool(bounce_events)
        bounce_pending=bool(latest_bounce and (
            not latest_outbound or latest_bounce>=latest_outbound
        ))
        if has_reply:promotion_real_reply.add(cid)
        if has_business_reply:promotion_business_reply.add(cid)
        if has_bounce:promotion_bounced.add(cid)
        if bounce_pending:promotion_bounce_pending.add(cid)
        if has_reply:
            outreach_status="客户有真实回复"
            if bounce_pending:outreach_status+=" · 另有退信待核查"
        elif bounce_pending:
            outreach_status="退信待核查"
        elif cid in promotion_waiting:
            outreach_status="待审批"
        elif cid in promotion_scheduled:
            outreach_status="已定时"
        elif cid in promotion_contacted:
            outreach_status=("已再次发出（曾退信，送达未确认）" if has_bounce
                             else "已发出（送达未确认）")
        else:
            outreach_status="尚未触达"
        entry.update({
            "outreach_status":outreach_status,
            "has_real_reply":has_reply,
            "has_business_reply":has_business_reply,
            "has_bounce":has_bounce,
            "bounce_pending":bounce_pending,
            "last_bounce_at":latest_bounce or None,
        })
    promoted.sort(key=lambda entry:(
        0 if entry.get("has_real_reply") else
        1 if entry.get("bounce_pending") else
        2 if entry.get("outreach_status")=="待审批" else
        3 if entry.get("outreach_status")=="已定时" else
        4 if entry.get("outreach_status","").startswith("已发出") else 5,
        str(entry.get("name") or "").casefold(),
    ))
    customers={r["status"]:int(r["n"]) for r in conn.execute(
        "SELECT status,COUNT(*) n FROM customers GROUP BY status"
    )}
    # Counts across imported/historic CRM clients are separate from discovery
    # conversion. Do not imply 75 outbound emails came from 3 promotions.
    latest=conn.execute(
        """SELECT id,status,completed_at,found_companies,new_candidates,
                  qualified_candidates,country_scope
           FROM discovery_runs WHERE created_by='daily_acquisition'
           ORDER BY started_at DESC,id DESC LIMIT 1"""
    ).fetchone()
    stalled=bool(active==0 or (active>0 and ready+category==0))
    bottlenecks=[{"key":k,"label":_BLOCKER_NAMES[k],"count":n}
                 for k,n in gap_count.most_common(5) if n>0 and k in _BLOCKER_NAMES]
    next_steps=NEXT.summarize(conn,prospects,gate_by_id,limit=8,repository=shared_repo)
    held_outcomes={
        r["contact_research_outcome"]:int(r["n"]) for r in conn.execute(
            """SELECT contact_research_outcome,COUNT(*) n
               FROM prospect_candidates WHERE discovery_status='on_hold'
               GROUP BY contact_research_outcome"""
        )
    }
    now_text=now.strftime("%Y-%m-%d %H:%M:%S")
    due=int(conn.execute(
        """SELECT COUNT(*) FROM prospect_candidates WHERE discovery_status='on_hold'
           AND next_contact_review_at IS NOT NULL
           AND next_contact_review_at<=?""",(now_text,),
    ).fetchone()[0])
    return {
        "ok":True,"version":VERSION,"as_of":now.strftime("%Y-%m-%d %H:%M:%S"),
        "headline":{
            "new_today":today_new,"new_14d":recent_new,
            "discoveries_total":len(prospects),
            "active_research":active,
            "ready_to_check":ready,
            "category_human_review":category,
            "held_for_evidence":states["held"],
            "rejected":states["rejected"],
            "promoted_to_crm":states["promoted"],
            "promoted_updated_14d":recent_promoted,
            "accepted_official_contact_any_state":official,
            "identity_country_buyer_fit_any_state":commercially_fit,
        },
        "mail_crm":{
            "awaiting_approval":mail.get("awaiting_approval",0),
            "scheduled":mail.get("scheduled",0),
            "sent":mail.get("sent",0),
            "delivery_unconfirmed":mail.get("delivery_unconfirmed",0),
            "customers_with_reply_status":customers.get("已回复",0),
            "population":"All CRM customers, not only discovery-promoted customers",
        },
        "discovery_outreach":{
            "promoted_customers":len(promoted),
            "promoted_customer_waiting_approval":len(promotion_waiting),
            "promoted_customer_scheduled":len(promotion_scheduled),
            "promoted_customer_sent":len(promotion_contacted),
            "promoted_customer_replied_status":len(promotion_replied),
            "promoted_customer_with_real_reply":len(promotion_real_reply),
            "promoted_customer_with_business_reply":len(promotion_business_reply),
            "promoted_customer_bounced":len(promotion_bounced),
            "promoted_customer_bounce_pending":len(promotion_bounce_pending),
            "human_category_draft_waiting":len(category_draft_waiting),
            "human_category_draft_sent":len(category_draft_sent),
            "customers":promoted[:10],
            "population":"Only prospect_candidates.crm_customer_id promoted from Discovery",
            "sent_semantics":"A sent outbox row is an outbound attempt, not delivery confirmation",
            "reply_semantics":"Real replies are counted from inbound CRM events; automatic replies, vacation notices, irrelevant spam and bounces are excluded",
            "bounce_semantics":"Bounce-pending means the latest email bounce is not followed by a later outbound email event; no automatic resend or company-wide invalidation is performed",
        },
        "stages":dict(states),"bottlenecks":bottlenecks,
        "most_actionable":items[:8],
        "conversion_priorities":next_steps,
        "official_category_supply":OFFICIAL_SUPPLY.report(conn),
        "held_contact_cache":HELD_CONTACT_CACHE.report(conn),
        "provider_evidence_recovery":PROVIDER_GAP.report(conn),
        "autonomous_acquisition_audit":AUTONOMY_AUDIT.report(
            conn,now=now,readiness=gate_by_id,include_mature_cohort=not compact
        ) if include_autonomy else None,
        "held_backlog":{
            "total":states["held"],"due_for_evidence_review":due,
            "verified_gateway_but_grade_blocked":held_outcomes.get("relevant_gateway_guard_blocked",0),
            "needs_verified_contact":held_outcomes.get("relevant_no_verified_contact",0),
            "provider_retry_hold":held_outcomes.get("provider_retry",0),
            "provider_missing_evidence_hold":held_outcomes.get("official_evidence_missing",0),
            "wa_lookup_hold":held_outcomes.get("wa_lookup_retry",0),
        },
        "pipeline_alert":(
            "目前新发现候选很多处于证据暂停，不能自动晋升或发开发信；"
            "优先补可信身份与联系人，缩短从发现到可开发的转化"
            if states["held"]>active else
            "优先推动已核验的候选通过既有资格检查与邮件审批"
        ),
        "latest_discovery":dict(latest) if latest else None,
        "safety":{"read_only":True,"no_outbound":True,
                  "cohorts_not_combined":True,
                  "category_interest_not_specific_grade_purchase":True,
                  "held_not_counted_as_actionable":True,
                  "sent_not_equated_to_delivery":True,
                  "reply_count_uses_inbound_events":True,
                  "bounce_does_not_auto_resend_or_invalidate_company":True},
    }
