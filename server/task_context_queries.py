"""Fixed, reviewed read-only context SQL contracts; no runtime SQL conversion.
The two list queries bind data as values, never SQL identifiers.
"""
QUERIES={
    "task": (
        """SELECT t.*,c.name AS customer_name,c.status AS customer_status,
                  c.excluded AS customer_excluded,c.exclude_reason,
                  c.first_touch_at,c.last_touch_at,c.updated_at AS customer_updated_at
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.id=?""",
        """SELECT t.*,c.name AS customer_name,c.status AS customer_status,
                  c.excluded AS customer_excluded,c.exclude_reason,
                  c.first_touch_at,c.last_touch_at,c.updated_at AS customer_updated_at
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.id=%s""",
    ),
    "contacts": (
        """SELECT * FROM contacts WHERE customer_id=?
           ORDER BY is_primary DESC,is_fallback DESC,id""",
        """SELECT * FROM contacts WHERE customer_id=%s
           ORDER BY is_primary DESC NULLS LAST,is_fallback DESC NULLS LAST,id""",
    ),
    "timeline": (
        """SELECT * FROM events WHERE customer_id=?
           ORDER BY COALESCE(occurred_at_bj,created_at) DESC,id DESC LIMIT 50""",
        """SELECT * FROM events WHERE customer_id=%s
           ORDER BY COALESCE(occurred_at_bj,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 50""",
    ),
    "outbound_event": (
        """SELECT * FROM events WHERE customer_id=? AND direction IN ('out','outbound')
           ORDER BY COALESCE(occurred_at_bj,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM events WHERE customer_id=%s AND direction IN ('out','outbound')
           ORDER BY COALESCE(occurred_at_bj,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "reply_event": (
        """SELECT * FROM events
           WHERE customer_id=? AND direction IN ('in','inbound')
             AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
             AND COALESCE(occurred_at_bj,'')<>''
           ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
        """SELECT * FROM events
           WHERE customer_id=%s AND direction IN ('in','inbound')
             AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
             AND COALESCE(occurred_at_bj,'')<>''
           ORDER BY occurred_at_bj DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "source_task": (
        """SELECT * FROM tasks WHERE id=? AND customer_id=?""",
        """SELECT * FROM tasks WHERE id=%s AND customer_id=%s""",
    ),
    "anchor_event": (
        """SELECT * FROM events WHERE id=? AND customer_id=?""",
        """SELECT * FROM events WHERE id=%s AND customer_id=%s""",
    ),
    "anchor_task_email": (
        """SELECT * FROM email_outbox
               WHERE customer_id=? AND task_id=?
                 AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
               ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM email_outbox
               WHERE customer_id=%s AND task_id=%s
                 AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
               ORDER BY COALESCE(sent_at,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "sent_email": (
        """SELECT * FROM email_outbox
           WHERE customer_id=? AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
           ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM email_outbox
           WHERE customer_id=%s AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
           ORDER BY COALESCE(sent_at,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "inbound_email": (
        """SELECT * FROM email_inbound
           WHERE customer_id=? AND kind='reply' AND match_status='applied'
           ORDER BY COALESCE(received_at_bj,updated_at,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM email_inbound
           WHERE customer_id=%s AND kind='reply' AND match_status='applied'
           ORDER BY COALESCE(received_at_bj,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "sent_whatsapp": (
        """SELECT * FROM whatsapp_outbox
           WHERE customer_id=?
             AND (status='sent' OR extension_status='sent' OR executed_at IS NOT NULL)
           ORDER BY COALESCE(executed_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM whatsapp_outbox
           WHERE customer_id=%s
             AND (status='sent' OR extension_status='sent' OR executed_at IS NOT NULL)
           ORDER BY COALESCE(executed_at,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "inbound_whatsapp": (
        """SELECT * FROM whatsapp_inbound
           WHERE customer_id=? AND direction='inbound' AND match_status='applied'
           ORDER BY COALESCE(timestamp_text,created_at,updated_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM whatsapp_inbound
           WHERE customer_id=%s AND direction='inbound' AND match_status='applied'
           ORDER BY COALESCE(timestamp_text,created_at,updated_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "latest_bounce": (
        """SELECT * FROM email_bounces
           WHERE customer_id=? AND match_status IN ('applied','contact_only')
           ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM email_bounces
           WHERE customer_id=%s AND match_status IN ('applied','contact_only')
           ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "bounce_addresses": (
        """SELECT DISTINCT bounce_addr FROM events
               WHERE customer_id=? AND TRIM(COALESCE(bounce_addr,''))<>''""",
        """SELECT DISTINCT bounce_addr FROM events
               WHERE customer_id=%s AND TRIM(COALESCE(bounce_addr,''))<>''""",
    ),
    "task_bounce": (
        """SELECT * FROM email_bounces
               WHERE event_id=? AND customer_id=?
                 AND match_status IN ('applied','contact_only')
               ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM email_bounces
               WHERE event_id=%s AND customer_id=%s
                 AND match_status IN ('applied','contact_only')
               ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "opportunity_email": (
        """SELECT e.* FROM email_outbox e
               WHERE e.customer_id=?
                 AND e.status NOT IN ('sent','sent_archive_failed','cancelled','failed')
                 AND (e.task_id IS NULL OR e.task_id IN (
                   SELECT id FROM tasks WHERE opportunity_id IS NULL OR opportunity_id=?
                 ))
               ORDER BY COALESCE(e.updated_at,e.created_at) DESC,e.id DESC""",
        """SELECT e.* FROM email_outbox e
               WHERE e.customer_id=%s
                 AND e.status NOT IN ('sent','sent_archive_failed','cancelled','failed')
                 AND (e.task_id IS NULL OR e.task_id IN (
                   SELECT id FROM tasks WHERE opportunity_id IS NULL OR opportunity_id=%s
                 ))
               ORDER BY COALESCE(e.updated_at,e.created_at) DESC NULLS LAST,e.id DESC NULLS LAST""",
    ),
    "opportunity_whatsapp": (
        """SELECT w.* FROM whatsapp_outbox w
               WHERE w.customer_id=? AND w.status NOT IN ('sent','cancelled','failed')
                 AND COALESCE(w.extension_status,'')<>'sent'
                 AND (w.task_id IS NULL OR w.task_id IN (
                   SELECT id FROM tasks WHERE opportunity_id IS NULL OR opportunity_id=?
                 ))
               ORDER BY COALESCE(w.updated_at,w.created_at) DESC,w.id DESC""",
        """SELECT w.* FROM whatsapp_outbox w
               WHERE w.customer_id=%s AND w.status NOT IN ('sent','cancelled','failed')
                 AND COALESCE(w.extension_status,'')<>'sent'
                 AND (w.task_id IS NULL OR w.task_id IN (
                   SELECT id FROM tasks WHERE opportunity_id IS NULL OR opportunity_id=%s
                 ))
               ORDER BY COALESCE(w.updated_at,w.created_at) DESC NULLS LAST,w.id DESC NULLS LAST""",
    ),
    "opportunity_tasks": (
        """SELECT * FROM tasks WHERE customer_id=? AND status='open'
                 AND (opportunity_id IS NULL OR opportunity_id=?)
               ORDER BY COALESCE(due_date,'9999-12-31'),id""",
        """SELECT * FROM tasks WHERE customer_id=%s AND status='open'
                 AND (opportunity_id IS NULL OR opportunity_id=%s)
               ORDER BY COALESCE(due_date,'9999-12-31'),id""",
    ),
    "active_email": (
        """SELECT * FROM email_outbox
               WHERE customer_id=? AND status NOT IN ('sent','sent_archive_failed','cancelled','failed')
               ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
        """SELECT * FROM email_outbox
               WHERE customer_id=%s AND status NOT IN ('sent','sent_archive_failed','cancelled','failed')
               ORDER BY COALESCE(updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST""",
    ),
    "active_whatsapp": (
        """SELECT * FROM whatsapp_outbox
               WHERE customer_id=? AND status NOT IN ('sent','cancelled','failed')
                 AND COALESCE(extension_status,'')<>'sent'
               ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
        """SELECT * FROM whatsapp_outbox
               WHERE customer_id=%s AND status NOT IN ('sent','cancelled','failed')
                 AND COALESCE(extension_status,'')<>'sent'
               ORDER BY COALESCE(updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST""",
    ),
    "open_tasks": (
        """SELECT * FROM tasks WHERE customer_id=? AND status='open'
               ORDER BY COALESCE(due_date,'9999-12-31'),id""",
        """SELECT * FROM tasks WHERE customer_id=%s AND status='open'
               ORDER BY COALESCE(due_date,'9999-12-31'),id""",
    ),
    "email_ai": (
        """SELECT * FROM email_reply_analysis WHERE customer_id=?
           ORDER BY COALESCE(analyzed_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM email_reply_analysis WHERE customer_id=%s
           ORDER BY COALESCE(analyzed_at,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "whatsapp_ai": (
        """SELECT * FROM whatsapp_reply_assist WHERE customer_id=?
           ORDER BY COALESCE(analyzed_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        """SELECT * FROM whatsapp_reply_assist WHERE customer_id=%s
           ORDER BY COALESCE(analyzed_at,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1""",
    ),
    "email_attempts": (
        """SELECT COUNT(*) FROM email_outbox
           WHERE customer_id=? AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))""",
        """SELECT COUNT(*) FROM email_outbox
           WHERE customer_id=%s AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))""",
    ),
    "whatsapp_attempts": (
        """SELECT COUNT(*) FROM whatsapp_outbox
           WHERE customer_id=?
             AND (status='sent' OR extension_status='sent' OR executed_at IS NOT NULL)""",
        """SELECT COUNT(*) FROM whatsapp_outbox
           WHERE customer_id=%s
             AND (status='sent' OR extension_status='sent' OR executed_at IS NOT NULL)""",
    ),
    "opportunity": (
        """SELECT * FROM sales_opportunities WHERE id=? AND customer_id=?""",
        """SELECT * FROM sales_opportunities WHERE id=%s AND customer_id=%s""",
    ),
    "linked_candidate": (
        """SELECT * FROM prospect_candidates
                   WHERE id=? AND crm_customer_id=?
                   ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
        """SELECT * FROM prospect_candidates
                   WHERE id=%s AND crm_customer_id=%s
                   ORDER BY COALESCE(updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST""",
    ),
    "active_opportunities": (
        """SELECT * FROM sales_opportunities
               WHERE customer_id=? AND stage NOT IN ('won','lost')
               ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
        """SELECT * FROM sales_opportunities
               WHERE customer_id=%s AND stage NOT IN ('won','lost')
               ORDER BY COALESCE(updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST""",
    ),
    "linked_candidates": (
        """SELECT * FROM prospect_candidates
               WHERE crm_customer_id=?
               ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
        """SELECT * FROM prospect_candidates
               WHERE crm_customer_id=%s
               ORDER BY COALESCE(updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST""",
    ),
    "user_baseline": (
        """SELECT MAX(changed_at) AS changed_at
               FROM change_log
               WHERE entity='tasks' AND entity_id=?
                 AND lower(COALESCE(actor,'')) IN ('web','user','human')
                 AND (
                   field IN (
                     'action','note','due_date','priority','kind','is_send',
                     'task_type','auto_policy','policy_json','requires_approval',
                     'max_attempts'
                   )
                   OR (
                     field='status'
                     AND lower(trim(COALESCE(new_value,'')))='open'
                   )
                 )""",
        """SELECT MAX(changed_at) AS changed_at
               FROM change_log
               WHERE entity='tasks' AND entity_id=%s
                 AND lower(COALESCE(actor,'')) IN ('web','user','human')
                 AND (
                   field IN (
                     'action','note','due_date','priority','kind','is_send',
                     'task_type','auto_policy','policy_json','requires_approval',
                     'max_attempts'
                   )
                   OR (
                     field='status'
                     AND lower(trim(COALESCE(new_value,'')))='open'
                   )
                 )""",
    ),
    "user_changes": (
        """SELECT * FROM change_log
               WHERE COALESCE(changed_at,'')>?
                 AND lower(COALESCE(actor,'')) IN ('web','user','human')
               ORDER BY changed_at DESC,id DESC LIMIT 200""",
        """SELECT * FROM change_log
               WHERE COALESCE(changed_at,'')>%s
                 AND lower(COALESCE(actor,'')) IN ('web','user','human')
               ORDER BY changed_at DESC NULLS LAST,id DESC NULLS LAST LIMIT 200""",
    ),
}

class TaskContextReader:
    def __init__(self,conn,*,dialect=None):
        from database_access import db_dialect
        actual=db_dialect(conn)
        if dialect is None or (dialect=="sqlite" and actual=="postgresql"):
            dialect=actual
        if dialect not in ("sqlite","postgresql"):
            raise ValueError("Unknown context dialect")
        self.conn=conn
        self.dialect=dialect

    def execute(self,key,args):
        if key=="anchor_event_email":
            cid,ids=args
            if not ids:raise ValueError("Empty anchor list")
            if self.dialect=="sqlite":
                sql="""SELECT * FROM email_outbox WHERE customer_id=? AND crm_event_id IN ("""+",".join("?" for _ in ids)+""")
                    AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
                    ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC LIMIT 1"""
                args=(cid,*ids)
            else:
                sql="""SELECT * FROM email_outbox WHERE customer_id=%s AND crm_event_id=ANY(%s)
                    AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
                    ORDER BY COALESCE(sent_at,updated_at,created_at) DESC NULLS LAST,id DESC NULLS LAST LIMIT 1"""
                args=(cid,list(ids))
        elif key=="source_evidence":
            ids,stamp=args
            if not ids:raise ValueError("Empty candidate list")
            if self.dialect=="sqlite":
                sql="""SELECT * FROM prospect_evidence WHERE candidate_id IN ("""+",".join("?" for _ in ids)+""")
                    AND COALESCE(created_at,'')>=? ORDER BY created_at DESC,id DESC"""
                args=(*ids,stamp)
            else:
                sql="""SELECT * FROM prospect_evidence WHERE candidate_id=ANY(%s)
                    AND COALESCE(created_at,'')>=%s ORDER BY created_at DESC NULLS LAST,id DESC NULLS LAST"""
                args=(list(ids),stamp)
        else:
            sql=QUERIES[key][int(self.dialect=="postgresql")]
        return self.conn.execute(sql,args)

    def one(self,key,args):
        row=self.execute(key,args).fetchone()
        return dict(row) if row else None

    def many(self,key,args):
        return [dict(r) for r in self.execute(key,args).fetchall()]
