"""Invalidate unsent no-reply tasks after an actual latest-outbound bounce."""
from __future__ import annotations
import json
from db import now_str

VERSION="bounce-followup-invalidation-v1"
TYPES=("no_reply_followup","low_frequency_review","lanjing_development_followup")


def latest_sent_bounced(conn,customer_id):
    row=conn.execute("""SELECT id,delivery_status,last_bounce_reason
      FROM email_outbox WHERE customer_id=? AND sent_at IS NOT NULL
        AND status IN ('sent','sent_archive_failed')
      ORDER BY sent_at DESC,id DESC LIMIT 1""",(customer_id,)).fetchone()
    return dict(row) if row and row["delivery_status"]=="bounced" else None


def reconcile(conn,*,apply=False,limit=800):
    stamp=now_str()
    rows=conn.execute("""SELECT id,customer_id,policy_json FROM tasks
       WHERE status='open' AND task_type IN (?,?,?)
       ORDER BY id LIMIT ?""",(*TYPES,max(1,min(int(limit),2000)))).fetchall()
    closed=[];protected=[]
    for task in rows:
        try:policy=json.loads(task["policy_json"] or "{}")
        except (TypeError,ValueError):policy={}
        if isinstance(policy,dict) and policy.get("channel")=="whatsapp":
            # An unrelated bounced email is not grounds to close an actual
            # WhatsApp branch. Channel switches require their own evidence.
            continue
        bounce=latest_sent_bounced(conn,task["customer_id"])
        if not bounce:continue
        inflight=conn.execute("""SELECT id FROM email_outbox WHERE task_id=?
         AND status IN ('approved','scheduled','sending','dispatching',
                        'delivery_unconfirmed') LIMIT 1""",
         (task["id"],)).fetchone()
        if inflight:
            protected.append({"task_id":task["id"],"outbox_id":inflight["id"]})
            continue
        reason=("sender_transport_block" if "blocklist" in
                str(bounce.get("last_bounce_reason") or "").lower()
                else "latest_outbound_bounced")
        closed.append({"task_id":task["id"],"customer_id":task["customer_id"],
                       "bounce_id":bounce["id"],"reason":reason})
        if apply:
            conn.execute("""UPDATE tasks SET status='cancelled',
              processing_state='bounce_invalidated',kind='waiting',
              is_send=0,requires_approval=0,updated_at=?,
              note=COALESCE(note,'')||? WHERE id=? AND status='open'""",
              (stamp,"\n最新外发 "+bounce["id"]+" 已退信；停止无回复催单，"+
               reason+"；不得把发件域名拦截当作客户拒绝联系。",task["id"]))
    if apply and closed:conn.commit()
    return {"ok":True,"version":VERSION,"closed":closed,"protected":protected,
            "sent":False,"approved":False}
