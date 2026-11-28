"""Read-only projection of saved retained-research decisions, not a new verdict."""
import json
import math
from urllib.parse import urlsplit

ROUTES={"pause_low_fit_review","exhausted_official_channels_review"}
TYPES={"lanjing_existing_contact_replacement","lanjing_existing_product_application_research"}

def _prefix_fields(raw):
    """Decode complete top-level members of a possibly truncated JSON object."""
    raw=str(raw or "").lstrip()
    if not raw.startswith("{"):return {},None,None
    decoder=json.JSONDecoder()
    result={};pos=1
    while pos<len(raw):
        while pos<len(raw) and raw[pos].isspace():pos+=1
        if pos>=len(raw) or raw[pos]=="}":break
        try:
            key,pos=decoder.raw_decode(raw,pos)
            while pos<len(raw) and raw[pos].isspace():pos+=1
            if not isinstance(key,str) or raw[pos:pos+1]!=":":break
            pos+=1
            while pos<len(raw) and raw[pos].isspace():pos+=1
        except ValueError:break
        try:value,pos=decoder.raw_decode(raw,pos)
        except ValueError:return result,key,raw[pos:]
        result[key]=value
        while pos<len(raw) and raw[pos].isspace():pos+=1
        if raw[pos:pos+1]!=",":break
        pos+=1
    return result,None,None

def _evidence(rows):
    result=[]
    for row in rows if isinstance(rows,list) else []:
        if not isinstance(row,dict):continue
        url=str(row.get("source_url") or "")[:1000]
        excerpt=str(row.get("excerpt") or "").strip()[:240]
        try: valid=urlsplit(url).scheme in ("http","https") and bool(urlsplit(url).hostname)
        except ValueError:valid=False
        if valid and excerpt:result.append({"source_url":url,"excerpt":excerpt})
        if len(result)>=3:break
    return result

def capture(route,research):
    review=research.get("ai_semantic_review") or {}
    return {"route":route,"review_status":review.get("status"),
            "decision":review.get("decision"),"confidence":review.get("confidence"),
            "reason":str(review.get("reason") or "")[:600],
            "ai_evidence":_evidence(review.get("grounded_evidence_refs")),
            "official_evidence":_evidence(research.get("official_evidence"))}

def presentation(task):
    if task.get("task_type") not in TYPES or task.get("processing_state")!="needs_human":return {}
    try:policy=json.loads(task.get("policy_json") or "{}")
    except (TypeError,ValueError):return {}
    if not isinstance(policy,dict):return {}
    route=policy.get("retained_agent_next_action")
    if route not in ROUTES:return {}
    saved=policy.get("retained_human_stop")
    legacy=not isinstance(saved,dict) or saved.get("route")!=route
    if legacy:
        research={}
        # Only the latest worker observation, never an older successful review.
        lines=[x for x in str(task.get("note") or "").splitlines()
               if x.startswith("Worker公开证据：") or x.startswith("Worker临时失败自动退避：")]
        if lines and lines[-1].startswith("Worker公开证据："):
            research,key,tail=_prefix_fields(lines[-1].split("：",1)[1])
            if key=="ai_semantic_review":
                review,_,_=_prefix_fields(tail)
                research["ai_semantic_review"]=review
        saved=capture(route,research)
    grounded=saved.get("review_status")=="reviewed"
    decision=saved.get("decision") if grounded else None
    confidence=saved.get("confidence") if grounded else None
    if not isinstance(confidence,(float,int)) or not math.isfinite(confidence) or not 0<=confidence<=1:confidence=None
    low=route=="pause_low_fit_review"
    reason=("AI 商业匹配判断为非目标买家，暂停自动开发，等待商业决策。"
            if low and decision=="nonbuyer" else
            "已记录低匹配度复核决定；历史 AI 判断细节不完整。"
            if low else "官方渠道研究达到复核条件，尚未找到可用的可靠联系人。")
    if decision=="nonbuyer" and confidence is not None:
        reason+=" AI 判断置信度 "+str(round(confidence*100))+"%。"
    return {"work_type":"business_judgment","work_title":"商业匹配度复核" if low else "联系人研究结果复核",
            "work_instruction":"判断是否暂停开发，或补充新的直接采购证据后继续研究。" if low else "确认是否有新的联系人线索，或暂停本轮开发。",
            "stop_reason":reason,"action_label":"查看客户与证据",
            "stop_details":{"route":route,"decision":decision,"confidence":confidence,
                            "ai_reason":str(saved.get("reason") or "")[:600] if grounded else "",
                            "ai_evidence":_evidence(saved.get("ai_evidence")) if grounded else [],
                            "official_evidence":_evidence(saved.get("official_evidence")),
                            "legacy_record":legacy,"reviewed_at":task.get("last_worker_at")}}
