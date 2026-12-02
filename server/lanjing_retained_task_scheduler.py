"""Read-only retained-account task prioritization; no prospect/outbound operations."""
from __future__ import annotations
import os
import re
import datetime as dt

# Work is controlled per orchestration cycle and by provider-specific safety,
# not by a global daily task counter.
DEFAULT_DAILY_MAX=None
HARD_MAX=None
MAX_CANDIDATES=200
AUTO_REPLY=re.compile(r"auto.?reply|out.of.office|automatic reply|自动回复|休假",re.I)
QUOTE=re.compile(r"报价|询价|quotation|request for quote|quote|price request|采购价格",re.I)
SAMPLE=re.compile(r"样品|寄样|试样|sample|trial testing",re.I)
TECH=re.compile(r"技术资料|规格|sds|coa|tds|msds|technical data|test report",re.I)
NOT_A_BUYER_LABEL=re.compile(
    r"^\s*(?:irganox|irgafos|antioxidant|uv[- ]?absorber)\s*[- ]?\d{2,5}\s*$",
    re.I,
)
LOW_FIT_CATEGORY=re.compile(
    r"检测/认证|实验室服务|工业设备/机械|饮料(?:OEM|及PET)|同业|助剂生产商",
    re.I,
)
DIRECTORY_NAMES={"tradewheel"}
BASE={"lanjing_existing_contact_replacement":60,
      "lanjing_existing_product_application_research":65}

def daily_max():
    """No global daily task ceiling; per-cycle and provider protections remain."""
    return None

def used_today(conn,stamp):
    return conn.execute(
        """SELECT COUNT(*) FROM tasks WHERE task_type IN
           ('lanjing_existing_contact_replacement',
            'lanjing_existing_country_research',
            'lanjing_existing_entity_check',
            'lanjing_existing_product_application_research')
           AND substr(last_worker_at,1,10)=?""",(stamp[:10],)).fetchone()[0]

def _history_signal_map(conn,rows):
    # Historical evidence changes PRIORITY ONLY; never contact authorization.
    try:
        lookup={x["legacy_customer_id"]:x["lanjing_customer_id"] for x in conn.execute(
            "SELECT legacy_customer_id,lanjing_customer_id FROM lanjing_history_links")}
    except Exception:
        return {}
    wanted={x["customer_id"] for x in rows}
    reverse={("KID:"+key):cid for key,cid in lookup.items() if cid in wanted}
    if not reverse:return {}
    try:
        import customer_knowledge_service as KNOWLEDGE
        archive=KNOWLEDGE._connect()
    except Exception:return {}
    scores={}
    try:
        # Aggregate in one read, instead of reopening the immutable archive
        # for each customer and burning 200 repeated history lookups.
        keys=list(reverse)
        for start in range(0,len(keys),150):
            chunk=keys[start:start+150]
            records=archive.execute(
               "SELECT customer_identity_id,summary FROM knowledge_evidence "
               "WHERE evidence_kind='customer_reply' AND direction IN ('in','inbound') "
               "AND customer_identity_id IN ("+",".join("?" for _ in chunk)+")",
               chunk)
            for r in records:
                text=str(r["summary"] or "")[:850]
                if AUTO_REPLY.search(text[:160]):continue
                level=(500 if SAMPLE.search(text) else
                       390 if QUOTE.search(text) else
                       220 if TECH.search(text) else 95)
                cid=reverse[r["customer_identity_id"]]
                scores[cid]=max(level,scores.get(cid,0))
    except Exception:return {}
    finally:archive.close()
    return scores

def choose(conn,*,now,limit=2,history_signals=None,owner_user_id=None,
           task_types=None):
    """Only due task IDs; never visits a website or changes the database."""
    stamp=now.strftime("%Y-%m-%d %H:%M:%S") if hasattr(now,"strftime") else str(now)
    kinds=tuple(task_types or (
        "lanjing_existing_contact_replacement",
        "lanjing_existing_product_application_research"))
    if not kinds:return []
    marks=",".join("?" for _ in kinds)
    owner_filter=" AND c.owner_user_id=? AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)" if owner_user_id else ""
    rows=[dict(x) for x in conn.execute(
        """SELECT t.*,c.excluded,c.name,c.domain,c.country,c.customer_type,
                  c.status customer_status
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.task_type IN ("""+marks+""")
             AND t.status='open'
             AND t.processing_state IN ('research_due','research_retry')
             AND COALESCE(t.worker_state,'')<>'needs_human'
             AND COALESCE(t.claimed_by,'')=''
             AND c.status NOT IN ('暂停','停止联系','不再开发','无效联系人','终止开发','排除','禁联')
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             """+owner_filter+"""
             AND t.due_date<=?
           ORDER BY t.due_date,t.id LIMIT ?""",
        (*kinds,*((owner_user_id,owner_user_id) if owner_user_id else ()),
         stamp,MAX_CANDIDATES))]
    if not rows:return []
    signals=history_signals if history_signals is not None else _history_signal_map(conn,rows)
    ranking=[]
    for row in rows:
        typ=row["task_type"]
        score=BASE.get(typ,0)+signals.get(row["customer_id"],0)
        # Never confuse product names, directories and distant services
        # with established buyers. Deprioritize only; do not exclude/delete.
        # Actual customer responses outweigh weak classification tags.
        if not signals.get(row["customer_id"],0):
            name=str(row.get("name") or "").strip()
            kind=str(row.get("customer_type") or "")
            if NOT_A_BUYER_LABEL.match(name):
                score-=1100
            elif name.casefold() in DIRECTORY_NAMES:
                score-=800
            elif LOW_FIT_CATEGORY.search(kind):
                score-=270
        # A previously contacted customer takes precedence over routine
        # backfill. A real reply is higher value than an unsourced cold lead.
        customer_stage=str(row.get("customer_status") or "")
        if customer_stage in ("已回复","报价中","寄样中","谈判中","跟进中"):
            score+=400
        elif customer_stage=="已发邮件":
            score+=240
        elif customer_stage=="待开发":
            score+=35
        score-=25*max(0,int(row.get("attempt_index") or 0))
        if typ=="lanjing_existing_product_application_research":
            score+=80
        if row.get("excluded"):score-=2000
        if not row.get("domain"):score-=45
        try:
            start=dt.datetime.strptime(str(row["due_date"])[:19],"%Y-%m-%d %H:%M:%S")
            end=dt.datetime.strptime(stamp[:19],"%Y-%m-%d %H:%M:%S")
            score+=min(120,max(0,int((end-start).total_seconds()//3600)))
        except (ValueError,TypeError):pass
        ranking.append((score,row))
    ranking.sort(key=lambda x:(-x[0],x[1]["due_date"],x[1]["id"]))
    max_items=max(0,min(int(limit),8))
    chosen=[]
    if max_items==0:return []
    chosen.append(ranking.pop(0))
    while ranking and len(chosen)<max_items:
        # Reserve one nearby-priority slot for a different lane to avoid the
        # 91 contact tasks permanently starving identity/country/product work.
        alternative=next((i for i,(s,t) in enumerate(ranking)
            if t["task_type"] not in {x["task_type"] for _,x in chosen}
            and s>=ranking[0][0]-190),None)
        selected=ranking.pop(alternative if alternative is not None else 0)
        chosen.append(selected)
    return [x for _,x in chosen]
