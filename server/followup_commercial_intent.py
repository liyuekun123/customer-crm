"""Full-thread intent and value preflight for no-reply commercial follow-ups.

The same request phrased differently is not a new sales objective.  This is a
conservative, explainable first-pass classifier, NOT a product/SKU word quota.
The writing Provider supplies the business judgement; the separate review
stage checks its draft against verified sent history.  Normal first reminders
must remain possible without new evidence.
"""
from __future__ import annotations

import hashlib
import json
import re
from email.utils import getaddresses

VERSION="followup-intent-v1-full-sent-history"
_REFERRAL_ACTION=re.compile(
    r"\b(?:forward|refer|introduce|redirect|route|connect|pass (?:this|it|my (?:note|message))|"
    r"point me|put me in touch|right person|who handles|appropriate (?:person|contact)|"
    r"responsible (?:person|colleague|contact)|contact (?:person|details))\b",re.I)
_PROCUREMENT=re.compile(
    r"\b(?:purchas\w*|procur\w*|sourc\w*|buyer|raw.material|"
    r"additive(?:s)?|technical evaluat\w*|colleague|department|"
    r"person responsible)\b",re.I)
_SIMPLE_NUDGE=re.compile(
    r"\b(?:follow(?:ing)? up|touch(?:ing)? base|gentle reminder|"
    r"any update|have (?:you|the team) had a chance|checking in|"
    r"would welcome the opportunity|looking forward to hearing)\b",re.I)
_TRADER_LABEL=re.compile(r"\b(?:trading supplier|trading company|as a trader)\b",re.I)
_CONCRETE=re.compile(
    r"\b(?:AO[- ]?\d{3,4}|UV[- ]?\d{2,4}|HALS[- ]?\d{2,4}|"
    r"BDP|DBDPE|APP|BHT|6PPD|LSZH|HFFR|ZHFR|"
    r"PVC cable(?: compound)?s?|UV masterbatch(?:es)?|"
    r"flame.retardant masterbatch(?:es)?|anti.rodent masterbatch(?:es)?|"
    r"intumescent|rubber tread|coating additives)\b",re.I)

def authored_body(value):
    """Ignore quoted RFC parents and the historical signature."""
    text=str(value or "")
    text=re.split(r"(?im)^\s*-{3,}\s*Original Message\s*-{3,}",text,maxsplit=1)[0]
    text=re.split(r"(?im)^\s*(?:Best|Kind) regards\s*[,]?",text,maxsplit=1)[0]
    return text.strip()

def intents(body):
    text=authored_body(body)
    concepts=[]
    if _REFERRAL_ACTION.search(text) and _PROCUREMENT.search(text):
        concepts.append("procurement_referral")
    if _SIMPLE_NUDGE.search(text):
        concepts.append("status_reminder")
    if _CONCRETE.search(text):
        concepts.append("specific_application_or_grade")
    if _TRADER_LABEL.search(text):
        concepts.append("unnecessary_trader_label")
    return concepts

def sent_history(conn,customer_id,recipient,mailbox_account_id=None):
    """Only verified sent outbox rows; no drafts, event-summary guesses or quotes."""
    target={x.strip().lower() for _,x in getaddresses([str(recipient or "")]) if x.strip()}
    if len(target)!=1:return []
    rows=conn.execute(
        """SELECT id,to_addr,body_text,sent_at,mailbox_account_id FROM email_outbox
           WHERE customer_id=? AND status='sent' AND sent_at IS NOT NULL
           ORDER BY sent_at ASC,id ASC""",(customer_id,)).fetchall()
    out=[]
    for source in rows:
        d=dict(source)
        if mailbox_account_id and d.get("mailbox_account_id") not in (None,mailbox_account_id):
            continue
        addresses={x.strip().lower() for _,x in getaddresses([d.get("to_addr") or ""]) if x.strip()}
        if not (target & addresses):
            continue
        core=authored_body(d.get("body_text") or "")
        out.append({"id":d["id"],"sent_at":d["sent_at"],
                    "recipient":next(iter(target)),"body":core,
                    "intents":intents(core)})
    return out

def summary(history):
    refs=[item for item in history if "procurement_referral" in item["intents"]]
    return {"source":"verified_sent_email_outbox","version":VERSION,
            "sent_count":len(history),"referral_count":len(refs),
            "referral_sent_ids":[item["id"] for item in refs],
            "last_sent_id":history[-1]["id"] if history else None,
            "sent_items":[{"id":item["id"],"sent_at":item["sent_at"],
                           "intents":item["intents"],"body":item["body"][:1700]}
                          for item in history[-8:]]}

def _has_reply(memory):
    return bool((memory or {}).get("customer_replies"))

def pre_decision(history,task,memory):
    """Research-first for repeated, unanswered gateway requests to same address.

    Business opportunity stages / a real customer reply override this signal.
    D7 with a single initial request is allowed. Research first is NOT an
    instruction to abandon or permanently suppress the customer.
    """
    info=summary(history)
    no_reply=str(task.get("task_type") or "") in {
        "no_reply_followup","lanjing_development_followup"}
    if no_reply and not _has_reply(memory) and info["referral_count"]>=2:
        return {"decision":"research_first",
                "reason":"same_recipient_multiple_unanswered_procurement_referrals",
                "history":info}
    return {"decision":"send_candidate","reason":"ordinary_followup_still_eligible",
            "history":info}

def assess_draft(history,task,memory,body):
    """Independent post-draft check of *intent*, not whole-body similarity.

    Reworded requests to the same info gateway are equivalent actions. One
    polite first reminder remains legitimate; actual new technical content is
    advisory for human review, not a product count requirement.
    """
    decision=pre_decision(history,task,memory)
    current=intents(body)
    before_specific=set()
    for item in history:
        before_specific.update(x.lower() for x in _CONCRETE.findall(item["body"]))
    current_specific={x.lower() for x in _CONCRETE.findall(authored_body(body))}
    new_specific=sorted(current_specific-before_specific)
    risks=[]
    if "unnecessary_trader_label" in current:
        risks.append("unnecessary_trading_supplier_label")
    if (decision["history"]["referral_count"]>=2
            and not _has_reply(memory)
            and str(task.get("task_type") or "") in {"no_reply_followup","lanjing_development_followup"}
            and ("procurement_referral" in current or
                 ("status_reminder" in current and not new_specific))
            and not new_specific):
        risks.append("repeated_procurement_referral_no_incremental_value")
    return {"version":VERSION,"risk_flags":risks,
            "intent_current":current,"new_specific_angles":new_specific,
            "prior_referral_ids":decision["history"]["referral_sent_ids"],
            "decision":("research_first" if "repeated_procurement_referral_no_incremental_value"
                        in risks else "send_candidate"),
            "reason":("same_procurement_referral_reworded_without_new_angle"
                      if "repeated_procurement_referral_no_incremental_value" in risks
                      else "followup_draft_may_be_reviewed"),
            "history_digest":hashlib.sha256(json.dumps(decision["history"],ensure_ascii=False,
                         sort_keys=True).encode()).hexdigest()}
