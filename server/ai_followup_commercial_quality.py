"""Evidence-grounded soft commercial quality review for CRM follow-ups.

No mandatory grade count, English phrase, paragraph quota or sending veto.
A concrete sent quote with no identifiable buyer-specific reference can
justify one bounded Provider rewrite before human approval.
"""
from __future__ import annotations
from datetime import date
import re

def _grade_mentioned(body,code):
    word=re.escape(str(code or "").strip()).replace(r"\-",r"[-\s]?")
    return bool(word and re.search(r"(?i)(?<![a-z0-9])"+word+r"(?![a-z0-9])",body))

def _date_mentioned(body,stamp):
    try: day=date.fromisoformat(str(stamp)[:10])
    except ValueError: return False
    long_name=day.strftime("%B").lower()
    short_name=long_name[:3]
    text=str(body or "").lower()
    alternatives=(day.isoformat(),f"{long_name} {day.day}",
                  f"{short_name} {day.day}",f"{day.day} {long_name}",
                  f"{day.day} {short_name}",f"{day.month}/{day.day}")
    return any(x in text for x in alternatives)

def assess(context,proposal):
    """Return reversible, explainable quality evidence, never hard errors."""
    c=context
    stage=getattr(c,"stage",None)
    if stage!="followup":
        return {"revision_needed":False,"notes":[],"basis":[]}
    corr=getattr(c,"correspondence",{}) or {}
    req=getattr(c,"stage_requirements",{}) or {}
    opp=req.get("latest_opportunity") or {}
    sales_stage=str(opp.get("stage") or "")
    body=str(getattr(proposal,"body","") or "")
    # Original CRM mail can quote the entire sent offer below the new prose;
    # that evidence must not satisfy the new paragraph's quality assessment.
    body=body.split("------------------ Original Message ------------------",1)[0]
    body="\n".join(s for s in body.splitlines() if not s.lstrip().startswith(">"))
    sent=corr.get("sent_email") or []
    quotes=corr.get("quote_history") or []
    notes=[]
    basis=[]
    if sales_stage=="quote_sample" and sent and quotes:
        codes=list(dict.fromkeys(str(q.get("product_code") or "").strip()
             for q in quotes if q.get("product_code")))
        quoted_days=[s.get("sent_at") for s in sent if s.get("sent_at")]
        anchored_grade=any(_grade_mentioned(body,code) for code in codes)
        anchored_date=any(_date_mentioned(body,day) for day in quoted_days)
        if not (anchored_grade or anchored_date):
            basis=[f"email_outbox:{s['id']}" for s in sent if s.get("id")][:4]
            basis.extend(f"quotes:{q['id']}" for q in quotes if q.get("id"))
            notes.append(
                "quote_followup_generic:已有可追溯的正式报价，但草稿未使用任何"
                "可识别的报价日期或所报型号；应由 AI 根据真实客户反馈判断最自然的"
                "报价回访角度，而非泛问采购计划。不得暗示旧价格仍有效。")
    # Other stages are not forced into quote-copy or an arbitrary SKU quota.
    return {"revision_needed":bool(notes),"notes":notes,
            "basis":list(dict.fromkeys(basis))[:12],
            "commercial_stage":sales_stage}
