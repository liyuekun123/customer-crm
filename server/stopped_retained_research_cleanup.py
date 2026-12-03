"""Retire internal research only after a human has stopped the customer."""
from db import now_str
from services import log_change

# Deliberately excludes communications, real inbound work and transport checks.
def retire(conn, *, customer_id=None, owner_user_id=None):
    where="""c.status='不再开发' AND t.status='open'
        AND t.task_type IN ('lanjing_existing_contact_replacement',
                            'lanjing_existing_product_application_research')
        AND t.is_send=0 AND t.requires_approval=0
        AND COALESCE(t.claimed_by,'')='' AND COALESCE(t.lease_until,'')=''
        AND t.outbound_account_id IS NULL
        AND t.event_id IS NULL AND t.source_event_id IS NULL AND t.sent_event_id IS NULL
        AND NOT EXISTS(SELECT 1 FROM email_outbox e WHERE e.task_id=t.id)
        AND NOT EXISTS(SELECT 1 FROM whatsapp_outbox w WHERE w.task_id=t.id)"""
    args=[]
    if customer_id:
        where+=" AND c.id=?";args.append(customer_id)
    if owner_user_id:
        where+=" AND c.owner_user_id=? AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)"
        args.extend((owner_user_id,owner_user_id))
    rows=conn.execute("SELECT t.id,t.processing_state FROM tasks t JOIN customers c ON c.id=t.customer_id WHERE "+where,args).fetchall()
    changed=[]
    for row in rows:
        stamp=now_str()
        n=conn.execute("""UPDATE tasks SET status='cancelled',processing_state='cancelled_by_owner',
            next_worker_at=NULL,updated_at=?,note=COALESCE(note,'')||?
            WHERE id=? AND id IN (SELECT t.id FROM tasks t JOIN customers c ON c.id=t.customer_id WHERE """+where+")",
            (stamp,"\n客户已人工设置不再开发；撤销未执行的内部研究任务，保留原始证据和历史。",row["id"],*args)).rowcount
        if n:
            log_change(conn,"tasks",row["id"],"status","open","cancelled",
                       reason="客户已人工停止开发；取消内部研究任务",actor="stopped_retained_research_cleanup")
            log_change(conn,"tasks",row["id"],"processing_state",row["processing_state"],"cancelled_by_owner",
                       reason="客户已人工停止开发；取消内部研究任务",actor="stopped_retained_research_cleanup")
            changed.append(row["id"])
    return changed
