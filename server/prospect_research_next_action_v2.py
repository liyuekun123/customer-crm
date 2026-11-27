"""Conservative, idempotent research-to-work handoff; NEVER author/send mail.

Business fit is a MODEL HYPOTHESIS even with verified source quotations.
An unfit judgement cannot silently mark a customer DNC or permanently close it.
"""
from __future__ import annotations

from db import IdGen, now_str
from importers import common as C

VERSION = 'prospect-next-action-v2'
FIT_OPTIONS = frozenset({'likely_fit', 'not_fit', 'uncertain'})
CONTACT_ACTION = ('背调后续：独立核实采购负责人或采购部门的公开原始来源；'
                  '无可核实联系人时说明原因，不猜测邮箱；不得自动发送')
CONTACT_TASK_TYPE = 'prospect_contact_verify_v2'
REVIEW_ACTION = ('背调后续：人工审核企业定位与商业机会推论、有效证据及反证；'
                 '决定继续开发或记录不匹配原因；不得自动发送')


def enqueue(conn, *, customer_id: str, source_task_id: str,
            verified: list[dict], buyer_fit_assessment: str,
            ledger_linked: bool) -> dict:
    covered = {x.get('dimension') for x in verified}
    if not {'identity','business','category'} <= covered:
        return {'created':False, 'reason':'core_evidence_incomplete'}
    if not ledger_linked:
        return {'created':False,'reason':'verified_evidence_not_in_ledger'}
    fit = buyer_fit_assessment if buyer_fit_assessment in FIT_OPTIONS else 'uncertain'
    # The only automatic handoff is another INTERNAL research task. A model
    # cannot approve a recipient, make a new draft, set DNC or close a buyer.
    task_type = CONTACT_TASK_TYPE if fit == 'likely_fit' else 'human_review'
    action = CONTACT_ACTION if fit == 'likely_fit' else REVIEW_ACTION
    existing = conn.execute(
        """SELECT id,status FROM tasks WHERE customer_id=? AND task_type=?
           AND action=? ORDER BY created_at,id LIMIT 1""",
        (customer_id,task_type,action),
    ).fetchone()
    if existing:
        return {'created':False,'task_id':existing['id'],
                'reason':'already_exists','type':task_type,'fit_hypothesis':fit}
    # Never make a second active contact request when one already exists.
    if task_type == CONTACT_TASK_TYPE:
        active = conn.execute(
            """SELECT id FROM tasks WHERE customer_id=? AND status='open'
                 AND task_type IN ('contact_research','prospect_contact_verify_v2')
                 ORDER BY id LIMIT 1""",
            (customer_id,),
        ).fetchone()
        if active:
            return {'created':False,'task_id':active['id'],
                    'reason':'contact_research_already_open','type':task_type}
    tid = C.add_task(conn,IdGen(conn,'tasks','TSK'),customer_id,
                     action=action,due_date=now_str()[:10])
    conn.execute(
        """UPDATE tasks SET task_type=?,processing_state=?,
           requires_approval=?,is_send=0,source_task_id=?,priority=?,
           updated_at=? WHERE id=?""",
        (task_type,'contact_due' if fit=='likely_fit' else 'needs_human',
         0 if fit=='likely_fit' else 1,source_task_id,
         'P1' if fit=='likely_fit' else 'P2',now_str(),tid),
    )
    return {'created':True,'task_id':tid,'type':task_type,
            'fit_hypothesis':fit,'outbound_created':0}
