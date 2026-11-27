"""SLO-07 read-only Supply trend, burn-rate and policy review."""
from __future__ import annotations
from collections import Counter
from typing import Any
import acquisition_supply_history as HISTORY

VERSION="acquisition-supply-trend-v1"
PHASE="SLO-07"
MIN_TREND_DAYS=3
POLICY_REVIEW_DAYS=7

def _ratio(actual:int,target:int)->float|None:
    return round(actual/target,4) if target>0 else None

def _avg(values:list[float])->float|None:
    return round(sum(values)/len(values),4) if values else None

def analyze(conn,*,through_date:str|None=None)->dict[str,Any]:
    trend=HISTORY.history_trend(conn,days=7,through_date=through_date)
    days=list(trend.get("days") or [])
    observed=len(days)
    complete=bool(trend.get("coverage_complete"))
    out={
        "version":VERSION,"phase":PHASE,"read_only":True,
        "observed_days":observed,"coverage_complete":complete,
        "trend_available":observed>=MIN_TREND_DAYS,
        "policy_review_available":complete and observed>=POLICY_REVIEW_DAYS,
        "trend":"insufficient_history","burn_rate":{},
        "persistent_deficit":{"available":observed>=MIN_TREND_DAYS,"primary":None,"days":0,"share":None},
        "policy_review":{"status":"observe","recommendation":"继续积累真实观测数据，暂不调整 Supply Policy。","reason":f"当前只有 {observed}/7 个真实观测日。","automatic_change":False},
        "safety":{"changes_targets":False,"changes_quality_gates":False,"changes_source_registry":False,"starts_discovery":False,"creates_second_worker":False,"auto_approve":False,"auto_schedule":False,"auto_send":False},
    }
    if not days:return out
    for label,actual_key,target_key,met_key in (("discovery","discovered","discovered_target","discovery_met"),("research","researched","researched_target","research_met")):
        ratios=[];met=0
        for day in days:
            actual=int(day.get(actual_key) or 0);target=int(day.get(target_key) or 0)
            ratio=1.0 if label=="discovery" and day.get("discovery_satisfied_by_inventory") else _ratio(actual,target)
            if ratio is not None:ratios.append(min(ratio,2.0))
            met+=int(bool(day.get(met_key)))
        out["burn_rate"][label]={"average":_avg(ratios),"met_days":met,"observed_days":observed,"healthy":bool(observed>=MIN_TREND_DAYS and met/observed>=0.8)}
    buyers=[int(x.get("buyer_icp") or 0) for x in days]
    development=[int(x.get("development_ready") or 0) for x in days]
    out["burn_rate"]["buyer_icp"]={"average_per_day":_avg([float(x) for x in buyers]),"total":sum(buyers)}
    out["burn_rate"]["development_ready"]={"average_per_day":_avg([float(x) for x in development]),"total":sum(development)}
    counts=Counter(str(x.get("primary_deficit") or "") for x in days if x.get("primary_deficit"))
    if counts and observed>=MIN_TREND_DAYS:
        primary,count=counts.most_common(1)[0]
        out["persistent_deficit"]={"available":True,"primary":primary,"days":count,"share":round(count/observed,4)}
    if observed>=MIN_TREND_DAYS:
        scores=[]
        for day in days:
            scores.append((int(bool(day.get("discovery_met")))+int(bool(day.get("research_met")))+min(int(day.get("buyer_icp") or 0)/3,1.0)+min(int(day.get("development_ready") or 0),1.0))/4)
        split=max(1,len(scores)//2);early=_avg(scores[:split]) or 0.0;late=_avg(scores[-split:]) or 0.0;delta=round(late-early,4)
        out["trend_score"]={"early":early,"late":late,"delta":delta}
        out["trend"]="improving" if delta>=0.15 else ("worsening" if delta<=-0.15 else "stable")
    if out["policy_review_available"]:
        p=out["persistent_deficit"];share=float(p.get("share") or 0)
        if p.get("primary") and share>=0.5:
            out["policy_review"]={"status":"review_recommended","recommendation":"人工复核 ICP / Evidence / Source 配置；保持当前质量门槛，不通过降门槛补量。","reason":f"{p['primary']} 在 {p['days']}/{observed} 个观测日成为主要缺口。","automatic_change":False}
        elif not out["burn_rate"]["discovery"]["healthy"] or not out["burn_rate"]["research"]["healthy"]:
            out["policy_review"]={"status":"review_recommended","recommendation":"人工复核 Acquisition 容量与来源供给；不自动提高目标或扩大搜索。","reason":"7 天 Discovery / Research burn-rate 未达到稳定供给标准。","automatic_change":False}
        else:
            out["policy_review"]={"status":"healthy","recommendation":"维持当前 Supply Policy，继续观察质量供给与恢复率。","reason":"完整 7 天窗口未发现持续性供给结构问题。","automatic_change":False}
    return out
