"""Pure read-only CRM-state → V2 communication stage projection.

The cadence module and stored due_date remain authoritative. No recalculating
new due dates, no task creation and no provisional WA notes promoted to sends.
"""
from __future__ import annotations
import datetime as dt
import re

VERSION="communication_stage_projector_v1"
STAGE_OFFSET={"NO_REPLY_D7":7,"NO_REPLY_D15":15,"NO_REPLY_D30":30,
              "QUIET_REVIEW_D90":90}
_STAGE_BY_INDEX={1:"NO_REPLY_D7",2:"NO_REPLY_D15",3:"NO_REPLY_D30"}
_ORDER={"NO_REPLY_D7":1,"NO_REPLY_D15":2,"NO_REPLY_D30":3,
        "QUIET_REVIEW_D90":4}


def _date(value):
    if not value:return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("T"," ")[:19])
    except (TypeError,ValueError):
        return None


def task_stage(task:dict) -> str | None:
    typ=str(task.get("task_type") or "")
    note=str(task.get("note") or "")
    if typ=="low_frequency_review":return "QUIET_REVIEW_D90"
    if typ not in ("no_reply_followup","lanjing_development_followup"):
        return None
    mark=re.search(r"\[first_touch=[^;\]]+;step=([234])\]",note)
    if mark:return _STAGE_BY_INDEX.get(int(mark.group(1))-1)
    step=re.search(r"\[cadence_step=([1-3])\]",note)
    if step:return _STAGE_BY_INDEX.get(int(step.group(1)))
    if "第7天" in note or "D7" in note:return "NO_REPLY_D7"
    if "第15天" in note or "D15" in note:return "NO_REPLY_D15"
    if "第30天" in note or "D30" in note:return "NO_REPLY_D30"
    return None


def _task_offset(task:dict, kind:str) -> int:
    """Calendar-day minimum from the task's own cadence v3 stamp, else legacy.

    Stage names keep their historical identifiers (NO_REPLY_D7 = follow-up 1,
    etc.); v3 tier x market offsets travel with the task note.
    """
    stamp=re.search(r"\[cadence_v3:[^\]]*;o=(\d+),(\d+),(\d+),(\d+);",
                    str(task.get("note") or ""))
    if stamp:
        return int(stamp.group(_ORDER[kind]))
    return STAGE_OFFSET[kind]


def project(snapshot:dict, *, as_of=None) -> dict:
    """Stage is advisory, not permission to approve/schedule/send."""
    now=_date(as_of or snapshot.get("built_at_bj"))
    if not now:raise ValueError("missing_projection_time")
    restrictions=snapshot.get("restrictions") or []
    hard=[r["code"] for r in restrictions if r.get("scope")=="hard"]
    last=snapshot.get("timeline") or {}
    commercial=snapshot.get("commercial") or {}
    tasks=snapshot.get("cadence_tasks") or []
    output={"schema_version":VERSION,"stage":"FIRST_TOUCH",
        "cadence_authority":"customer_cadence_service",
        "due_at_bj":None,"source_task_id":None,
        "reason_codes":[],"blockers":hard[:],"send_permission":"none"}
    if hard:
        output["stage"]="PAUSED_STOPPED"
        output["reason_codes"].append("customer_or_contact_hard_stop")
        return output
    samples=commercial.get("samples") or []
    ongoing_sample=next((x for x in samples if x.get("status")
          not in ("cancelled","completed","rejected")),None)
    if ongoing_sample:
        output["stage"]="SAMPLE_TRIAL"
        output["reason_codes"].append("recorded_sample_workflow")
        return output
    opportunities=commercial.get("opportunities") or []
    for opportunity in opportunities:
        stage=str(opportunity.get("stage") or "").lower()
        if any(x in stage for x in ("quote","rfq","quotation","报价","询价")):
            output["stage"]="RFQ_QUOTE"
            output["reason_codes"].append("active_quote_opportunity")
            return output
        if any(x in stage for x in ("negotiation","terms","谈判","条款")):
            output["stage"]="NEGOTIATION"
            output["reason_codes"].append("commercial_terms_discussion")
            return output
        if any(x in stage for x in ("sample","trial","样品","试验")):
            output["stage"]="SAMPLE_TRIAL"
            output["reason_codes"].append("active_sample_opportunity")
            return output
    email_reply=last.get("last_verified_email_reply_at_bj")
    real_send=last.get("last_real_send_at_bj")
    if last.get("verified_whatsapp_reply_count") or (
       email_reply and (not real_send or str(email_reply)>=str(real_send))):
        output["stage"]="REPLIED_CLARIFY"
        output["reason_codes"].append("verified_buyer_reply")
        return output
    if any(task.get("task_type")=="lanjing_existing_contact_replacement"
           and _date(task.get("due_date")) and _date(task["due_date"])<=now
           for task in tasks):
        output["stage"]="REFERRAL_ROTATION"
        output["reason_codes"].append("existing_contact_replacement_task_due")
        return output
    if (last.get("active_mail_drafts") or last.get("active_whatsapp_drafts")):
        output["stage"]="FOLLOWUP_PENDING"
        output["reason_codes"].append("existing_active_outbox_protected")
        return output
    if not real_send:
        output["reason_codes"].append("no_confirmed_send")
        return output
    if tasks:
        eligible=[]
        for task in tasks:
            kind=task_stage(task)
            if not kind:continue
            due=_date(task.get("due_date"))
            offset=_task_offset(task,kind)
            # Minimum time is calendar-day based. Actual customer workday
            # correction and minimum interval are enforced by the old service.
            first=last.get("first_real_send_at_bj") or real_send
            first_at=_date(first)
            age=(now.date()-first_at.date()).days if first_at else -1
            if due and due<=now and age>=offset:
                eligible.append(( _ORDER[kind],due,task,kind ))
        if eligible:
            eligible.sort(key=lambda x:(x[0],x[1],str(x[2].get("id"))))
            _,due,task,kind=eligible[0]
            output.update({"stage":kind,"due_at_bj":str(task.get("due_date")),
                "source_task_id":task.get("id")})
            output["reason_codes"].append("existing_due_task_and_actual_send")
            return output
    output["stage"]="FOLLOWUP_PENDING"
    output["reason_codes"].append("real_send_but_no_mature_due_stage")
    return output
