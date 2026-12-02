"""Explicit native read-only queue queries, shared original ordering."""
OPEN_TASKS_SQLITE="""SELECT t.*,c.name AS customer_name,c.status AS customer_status,
                  c.domain AS customer_domain,c.profile_md AS customer_profile_md,
                  c.notes AS customer_notes,c.last_touch_at,c.first_touch_at,
                  c.updated_at AS customer_updated_at
           FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open'
             AND COALESCE(t.task_type,'')<>'lanjing_pool_research'
             AND COALESCE(t.task_type,'')<>'prospect_post_promotion_v3'
             AND COALESCE(t.task_type,'')<>'lanjing_development_activate'
             AND COALESCE(t.task_type,'')<>'lanjing_development_followup'
             AND NOT (t.task_type='first_touch'
                 AND COALESCE(t.note,'') LIKE '洛可历史有效回复/转介优先开发%'
                 AND EXISTS (
                 SELECT 1 FROM email_outbox eo WHERE eo.task_id=t.id
                   AND eo.status IN ('draft','awaiting_approval','approved','scheduled','sending')
                 ))
           ORDER BY CASE WHEN t.due_date IS NULL THEN 1 ELSE 0 END,
                    t.due_date,t.priority,t.id"""

OPEN_TASKS_POSTGRES="""SELECT t.*,c.name AS customer_name,c.status AS customer_status,
                  c.domain AS customer_domain,c.profile_md AS customer_profile_md,
                  c.notes AS customer_notes,c.last_touch_at,c.first_touch_at,
                  c.updated_at AS customer_updated_at
           FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open'
             AND COALESCE(t.task_type,'')<>'lanjing_pool_research'
             AND COALESCE(t.task_type,'')<>'prospect_post_promotion_v3'
             AND COALESCE(t.task_type,'')<>'lanjing_development_activate'
             AND COALESCE(t.task_type,'')<>'lanjing_development_followup'
             AND NOT (t.task_type='first_touch'
                 AND COALESCE(t.note,'') LIKE '洛可历史有效回复/转介优先开发%'
                 AND EXISTS (
                 SELECT 1 FROM email_outbox eo WHERE eo.task_id=t.id
                   AND eo.status IN ('draft','awaiting_approval','approved','scheduled','sending')
                 ))
           ORDER BY CASE WHEN t.due_date IS NULL THEN 1 ELSE 0 END,
                    t.due_date COLLATE "C" NULLS FIRST,t.priority COLLATE "C" NULLS FIRST,t.id COLLATE "C" """

PENDING_APPROVAL_POSTGRES="""SELECT EXISTS(
  SELECT 1 FROM email_outbox WHERE task_id=%s AND status NOT IN ('sent','cancelled')
     AND COALESCE(approval_status,'') IN ('awaiting_approval','approved')
  UNION ALL
  SELECT 1 FROM whatsapp_outbox WHERE task_id=%s AND status NOT IN ('sent','cancelled')
     AND COALESCE(approval_status,'') IN ('awaiting_approval','approved'))"""
CURRENT_GATE_POSTGRES="""SELECT * FROM task_gates WHERE task_id=%s AND status='open'
    ORDER BY entered_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT 1"""
