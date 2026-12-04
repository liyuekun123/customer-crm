"""Original procurement selection SQL; fixed dialect templates."""

URGENT_SQLITE = "SELECT c.* FROM crm_contact_recovery_jobs j\n               JOIN customers c ON c.id=j.customer_id\n               JOIN crm_procurement_research r ON r.customer_id=c.id\n               WHERE j.state='researching'\n                 AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.customer_id=c.id AND t.status='open' AND t.note LIKE '【连续邮箱满：暂停自动联系人背调】%')\n                 AND coalesce(c.excluded,0)=0\n                 AND coalesce(c.merged_into,'')=''\n                 AND coalesce(c.domain,'')<>''\n                 AND r.status IN ('deferred','retry','done_no_buyer',\n                                  'identity_hold')\n                 AND (r.next_due_at IS NULL OR r.next_due_at<=?)\n                 AND r.attempt_count<\n                     coalesce(j.research_attempts_at_start,r.attempt_count)+3\n                 AND (SELECT count(*) FROM provider_call_audit pa\n                      WHERE pa.customer_id=c.id\n                        AND pa.task_name='discover_procurement_contacts_v1'\n                        AND substr(pa.started_at,1,10)=substr(?,1,10))<2\n               ORDER BY j.created_at,j.id LIMIT 1"
URGENT_POSTGRES = 'SELECT c.* FROM crm_contact_recovery_jobs j\n               JOIN customers c ON c.id=j.customer_id\n               JOIN crm_procurement_research r ON r.customer_id=c.id\n               WHERE j.state=\'researching\'\n                 AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.customer_id=c.id AND t.status=\'open\' AND t.note LIKE \'【连续邮箱满：暂停自动联系人背调】%%\')\n                 AND coalesce(c.excluded,0)=0\n                 AND coalesce(c.merged_into,\'\')=\'\'\n                 AND coalesce(c.domain,\'\')<>\'\'\n                 AND r.status IN (\'deferred\',\'retry\',\'done_no_buyer\',\n                                  \'identity_hold\')\n                 AND (r.next_due_at IS NULL OR r.next_due_at<=%s)\n                 AND r.attempt_count<\n                     coalesce(j.research_attempts_at_start,r.attempt_count)+3\n                 AND (SELECT count(*) FROM provider_call_audit pa\n                      WHERE pa.customer_id=c.id\n                        AND pa.task_name=\'discover_procurement_contacts_v1\'\n                        AND substr(pa.started_at,1,10)=substr(%s,1,10))<2\n               ORDER BY j.created_at NULLS FIRST,j.id LIMIT 1'

AUTOMATIC_SQLITE = """SELECT c.* FROM customers c
           LEFT JOIN crm_procurement_research r ON r.customer_id=c.id
           WHERE COALESCE(c.merged_into,'')=''
             AND COALESCE(r.status,'')<>'result_review'
             {business_gate}
             AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.customer_id=c.id AND t.status='open' AND t.note LIKE '【连续邮箱满：暂停自动联系人背调】%')
             AND COALESCE(c.domain,'')<>''
             AND (c.excluded=0 OR (
                  c.source_primary='Customer Intake' AND c.status='待背调'))
             AND c.status IN ('待开发','待背调','已发邮件','已发WhatsApp','已双渠道发送')
             -- A single customer must never burn every new-AI research slot
             -- in the same day, even if another pipeline reopens its review.
             AND (SELECT COUNT(*) FROM provider_call_audit a
                  WHERE a.task_name='discover_procurement_contacts_v1'
                    AND a.customer_id=c.id
                    AND substr(a.started_at,1,10)=substr(?,1,10)
                    {proven_reuse_clause})<2
             AND (
                  r.customer_id IS NULL
                  OR r.version<>?
                  OR (r.status='retry' AND r.attempt_count<3
                      AND r.next_due_at<=?)
                  OR (r.status='deferred' AND r.next_due_at<=?)
                  OR (r.status='identity_hold' AND r.next_due_at<=?)
                  OR (r.status='done_no_buyer'
                      AND r.next_due_at<=?)
                  {prospect_done_due}
                  -- One bounded recovery for *previously persisted* malformed
                  -- legal-suffix queries that exhausted every source lane.
                  -- Do not reset the audit/count or retry proper no-buyer
                  -- records before their normal cooldown.
                  OR (r.status='done_no_buyer' AND r.attempt_count=1
                      AND json_valid(r.queries_json)
                      AND EXISTS (
                        SELECT 1 FROM json_each(r.queries_json) q
                        WHERE instr(coalesce(
                            json_extract(q.value,'$.query'),''),' ., .')>0
                          AND json_extract(q.value,'$.status')=
                              'off_topic_results_not_company_evidence'))
                  OR (r.status='running' AND r.updated_at<?)
                  OR EXISTS (
                    SELECT 1 FROM lanjing_generic_prewrite_reviews pw
                    WHERE pw.customer_id=c.id AND pw.state='research'
                      AND (pw.deadline_date>=substr(?,1,10) OR NOT EXISTS (
                          SELECT 1 FROM provider_call_audit pa
                          WHERE pa.customer_id=c.id
                            AND pa.task_name='discover_procurement_contacts_v1'
                            AND pa.started_at>=pw.started_at
                            AND pa.status='completed' {new_receipt_clause}))
                      AND (SELECT COUNT(DISTINCT {receipt_distinct})
                           FROM provider_call_audit pa
                           WHERE pa.customer_id=c.id
                             AND pa.task_name='discover_procurement_contacts_v1'
                             AND pa.started_at>=pw.started_at
                             AND pa.status='completed'
                             {new_receipt_clause})<2
                      AND (r.customer_id IS NULL
                        OR (r.status IN ('retry','deferred','identity_hold',
                                        'done_no_buyer')
                            AND r.next_due_at<=?)
                        OR (r.status IN ('deferred','done_no_buyer')
                            AND r.updated_at<pw.started_at))
                  )
                  OR EXISTS (
                    SELECT 1 FROM lanjing_generic_draft_reviews g
                    JOIN email_outbox m ON m.id=g.email_id
                    WHERE g.customer_id=c.id AND g.state IN
                        ('research','waiting_qualified_contact')
                      AND m.status='awaiting_approval'
                      AND m.approval_status='awaiting_approval'
                      AND m.review_held_at IS NOT NULL
                      AND (g.deadline_date>=substr(?,1,10) OR g.research_attempts=0)
                      AND g.research_attempts<2
                      AND (r.customer_id IS NULL
                           OR (r.status IN
                                ('retry','deferred','identity_hold','done_no_buyer')
                               AND r.next_due_at<=?)
                           OR (r.status='deferred'
                               AND substr(r.next_due_at,1,10)<=substr(?,1,10))
                           OR (r.status='done_no_buyer'
                               AND r.updated_at < g.started_at
                               AND g.research_attempts=0))
                  )
             )
           ORDER BY {owner_order}
             CASE
               WHEN EXISTS (
                 SELECT 1 FROM lanjing_generic_prewrite_reviews pw
                 WHERE pw.customer_id=c.id AND pw.state='research'
                   AND (pw.deadline_date>=substr(?,1,10) OR NOT EXISTS (
                          SELECT 1 FROM provider_call_audit pa
                          WHERE pa.customer_id=c.id
                            AND pa.task_name='discover_procurement_contacts_v1'
                            AND pa.started_at>=pw.started_at
                            AND pa.status='completed' {new_receipt_clause}))
                   AND (SELECT COUNT(DISTINCT {receipt_distinct})
                        FROM provider_call_audit pa
                        WHERE pa.customer_id=c.id
                          AND pa.task_name='discover_procurement_contacts_v1'
                          AND pa.started_at>=pw.started_at
                          AND pa.status='completed'
                          {new_receipt_clause})<2
                   AND (r.customer_id IS NULL
                     OR (r.status IN ('retry','deferred','identity_hold',
                                     'done_no_buyer') AND r.next_due_at<=?)
                     OR (r.status IN ('deferred','done_no_buyer')
                         AND r.updated_at<pw.started_at))
               ) THEN -2
               WHEN EXISTS (
                 SELECT 1 FROM lanjing_generic_draft_reviews g
                 JOIN email_outbox m ON m.id=g.email_id
                 WHERE g.customer_id=c.id AND g.state IN
                        ('research','waiting_qualified_contact')
                   AND m.status='awaiting_approval'
                   AND m.approval_status='awaiting_approval'
                   AND m.review_held_at IS NOT NULL
                   AND (g.deadline_date>=substr(?,1,10) OR g.research_attempts=0)
                   AND g.research_attempts<2
                   AND (r.customer_id IS NULL
                        OR (r.status IN
                             ('retry','deferred','identity_hold','done_no_buyer')
                            AND r.next_due_at<=?)
                        OR (r.status='deferred'
                            AND substr(r.next_due_at,1,10)<=substr(?,1,10))
                        OR (r.status='done_no_buyer'
                            AND r.updated_at < g.started_at
                            AND g.research_attempts=0))
               ) THEN -1
               WHEN r.status IN ('retry','deferred') AND EXISTS (
                 SELECT 1 FROM lanjing_generic_draft_reviews g
                 JOIN email_outbox m ON m.id=g.email_id
                 JOIN change_log cl ON cl.entity='lanjing_generic_draft_reviews'
                   AND cl.entity_id=g.email_id AND cl.field='dependency_research_reopened'
                 WHERE g.customer_id=c.id AND g.state='research'
                   AND g.research_attempts<2
                   AND m.status='awaiting_approval'
                   AND m.approval_status='awaiting_approval'
                   AND m.review_held_at IS NOT NULL
               ) THEN -1
               -- Phone-only cards with completed first-party identity are
               -- otherwise trapped in intake research-deferred. Prioritize
               -- their bounded independent buyer search over generic leads;
               -- this is research priority, not contact/send eligibility.
               WHEN EXISTS (
                 SELECT 1 FROM crm_intake_trial_jobs t
                 JOIN crm_intake_research_jobs j ON j.customer_id=t.customer_id
                 WHERE t.customer_id=c.id
                   AND t.stage='card_phone_research_deferred'
                   AND t.outbox_id IS NULL AND j.status='done'
                   AND json_valid(j.result_json)
                   AND CAST(json_extract(j.result_json,'$.official_evidence')
                            AS INTEGER)>0
               ) THEN 0
               {conversion_order}
               {prospect_order}
               WHEN EXISTS (
                 SELECT 1 FROM email_outbox m WHERE m.customer_id=c.id
                   AND m.status IN ('draft','awaiting_approval')
               ) THEN 1 ELSE 2 END,
             CASE
               WHEN LOWER(COALESCE(c.country,'')) IN (
                 '韩国','south korea','korea','马来西亚','malaysia','新加坡','singapore',
                 '越南','vietnam','viet nam','德国','germany','意大利','italy','法国','france',
                 '西班牙','spain','葡萄牙','portugal','荷兰','netherlands','比利时','belgium',
                 '波兰','poland','捷克','czech republic','czechia','罗马尼亚','romania',
                 '英国','united kingdom','uk','奥地利','austria','瑞士','switzerland',
                 '瑞典','sweden','芬兰','finland','丹麦','denmark','挪威','norway',
                 '爱尔兰','ireland','匈牙利','hungary','保加利亚','bulgaria','希腊','greece'
               ) THEN 0
               WHEN LOWER(COALESCE(c.country,'')) IN (
                 '印度','india','巴基斯坦','pakistan','孟加拉','bangladesh','斯里兰卡','sri lanka'
               ) THEN 2
               ELSE 1 END,
             c.created_at DESC
           LIMIT 1"""

AUTOMATIC_POSTGRES = """SELECT c.* FROM customers c
           LEFT JOIN crm_procurement_research r ON r.customer_id=c.id
           WHERE COALESCE(c.merged_into,'')=''
             AND COALESCE(r.status,'')<>'result_review'
             {business_gate}
             AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.customer_id=c.id AND t.status='open' AND t.note LIKE '【连续邮箱满：暂停自动联系人背调】%%')
             AND COALESCE(c.domain,'')<>''
             AND (c.excluded=0 OR (
                  c.source_primary='Customer Intake' AND c.status='待背调'))
             AND c.status IN ('待开发','待背调','已发邮件','已发WhatsApp','已双渠道发送')
             -- A single customer must never burn every new-AI research slot
             -- in the same day, even if another pipeline reopens its review.
             AND (SELECT COUNT(*) FROM provider_call_audit a
                  WHERE a.task_name='discover_procurement_contacts_v1'
                    AND a.customer_id=c.id
                    AND substr(a.started_at,1,10)=substr(%s,1,10)
                    {proven_reuse_clause})<2
             AND (
                  r.customer_id IS NULL
                  OR r.version<>%s
                  OR (r.status='retry' AND r.attempt_count<3
                      AND r.next_due_at<=%s)
                  OR (r.status='deferred' AND r.next_due_at<=%s)
                  OR (r.status='identity_hold' AND r.next_due_at<=%s)
                  OR (r.status='done_no_buyer'
                      AND r.next_due_at<=%s)
                  {prospect_done_due}
                  -- One bounded recovery for *previously persisted* malformed
                  -- legal-suffix queries that exhausted every source lane.
                  -- Do not reset the audit/count or retry proper no-buyer
                  -- records before their normal cooldown.
                  OR (r.status='done_no_buyer' AND r.attempt_count=1

                      AND EXISTS (
                        SELECT 1 FROM jsonb_array_elements(
                          CASE WHEN pg_input_is_valid(r.queries_json,'jsonb') THEN
                            CASE jsonb_typeof(r.queries_json::jsonb)
                              WHEN 'array' THEN r.queries_json::jsonb
                              WHEN 'object' THEN (SELECT COALESCE(jsonb_agg(v),'[]'::jsonb) FROM jsonb_each(r.queries_json::jsonb) AS obj(k,v))
                              ELSE jsonb_build_array(r.queries_json::jsonb) END
                            ELSE '[]'::jsonb END) AS q(value)
                        WHERE strpos(coalesce(q.value->>'query',''),' ., .')>0
                          AND q.value->>'status'=
                              'off_topic_results_not_company_evidence'))
                  OR (r.status='running' AND r.updated_at<%s)
                  OR EXISTS (
                    SELECT 1 FROM lanjing_generic_prewrite_reviews pw
                    WHERE pw.customer_id=c.id AND pw.state='research'
                      AND (pw.deadline_date>=substr(%s,1,10) OR NOT EXISTS (
                          SELECT 1 FROM provider_call_audit pa
                          WHERE pa.customer_id=c.id
                            AND pa.task_name='discover_procurement_contacts_v1'
                            AND pa.started_at>=pw.started_at
                            AND pa.status='completed' {new_receipt_clause}))
                      AND (SELECT COUNT(DISTINCT {receipt_distinct})
                           FROM provider_call_audit pa
                           WHERE pa.customer_id=c.id
                             AND pa.task_name='discover_procurement_contacts_v1'
                             AND pa.started_at>=pw.started_at
                             AND pa.status='completed'
                             {new_receipt_clause})<2
                      AND (r.customer_id IS NULL
                        OR (r.status IN ('retry','deferred','identity_hold',
                                        'done_no_buyer')
                            AND r.next_due_at<=%s)
                        OR (r.status IN ('deferred','done_no_buyer')
                            AND r.updated_at<pw.started_at))
                  )
                  OR EXISTS (
                    SELECT 1 FROM lanjing_generic_draft_reviews g
                    JOIN email_outbox m ON m.id=g.email_id
                    WHERE g.customer_id=c.id AND g.state IN
                        ('research','waiting_qualified_contact')
                      AND m.status='awaiting_approval'
                      AND m.approval_status='awaiting_approval'
                      AND m.review_held_at IS NOT NULL
                      AND (g.deadline_date>=substr(%s,1,10) OR g.research_attempts=0)
                      AND g.research_attempts<2
                      AND (r.customer_id IS NULL
                           OR (r.status IN
                                ('retry','deferred','identity_hold','done_no_buyer')
                               AND r.next_due_at<=%s)
                           OR (r.status='deferred'
                               AND substr(r.next_due_at,1,10)<=substr(%s,1,10))
                           OR (r.status='done_no_buyer'
                               AND r.updated_at < g.started_at
                               AND g.research_attempts=0))
                  )
             )
           ORDER BY {owner_order}
             CASE
               WHEN EXISTS (
                 SELECT 1 FROM lanjing_generic_prewrite_reviews pw
                 WHERE pw.customer_id=c.id AND pw.state='research'
                   AND (pw.deadline_date>=substr(%s,1,10) OR NOT EXISTS (
                          SELECT 1 FROM provider_call_audit pa
                          WHERE pa.customer_id=c.id
                            AND pa.task_name='discover_procurement_contacts_v1'
                            AND pa.started_at>=pw.started_at
                            AND pa.status='completed' {new_receipt_clause}))
                   AND (SELECT COUNT(DISTINCT {receipt_distinct})
                        FROM provider_call_audit pa
                        WHERE pa.customer_id=c.id
                          AND pa.task_name='discover_procurement_contacts_v1'
                          AND pa.started_at>=pw.started_at
                          AND pa.status='completed'
                          {new_receipt_clause})<2
                   AND (r.customer_id IS NULL
                     OR (r.status IN ('retry','deferred','identity_hold',
                                     'done_no_buyer') AND r.next_due_at<=%s)
                     OR (r.status IN ('deferred','done_no_buyer')
                         AND r.updated_at<pw.started_at))
               ) THEN -2
               WHEN EXISTS (
                 SELECT 1 FROM lanjing_generic_draft_reviews g
                 JOIN email_outbox m ON m.id=g.email_id
                 WHERE g.customer_id=c.id AND g.state IN
                        ('research','waiting_qualified_contact')
                   AND m.status='awaiting_approval'
                   AND m.approval_status='awaiting_approval'
                   AND m.review_held_at IS NOT NULL
                   AND (g.deadline_date>=substr(%s,1,10) OR g.research_attempts=0)
                   AND g.research_attempts<2
                   AND (r.customer_id IS NULL
                        OR (r.status IN
                             ('retry','deferred','identity_hold','done_no_buyer')
                            AND r.next_due_at<=%s)
                        OR (r.status='deferred'
                            AND substr(r.next_due_at,1,10)<=substr(%s,1,10))
                        OR (r.status='done_no_buyer'
                            AND r.updated_at < g.started_at
                            AND g.research_attempts=0))
               ) THEN -1
               WHEN r.status IN ('retry','deferred') AND EXISTS (
                 SELECT 1 FROM lanjing_generic_draft_reviews g
                 JOIN email_outbox m ON m.id=g.email_id
                 JOIN change_log cl ON cl.entity='lanjing_generic_draft_reviews'
                   AND cl.entity_id=g.email_id AND cl.field='dependency_research_reopened'
                 WHERE g.customer_id=c.id AND g.state='research'
                   AND g.research_attempts<2
                   AND m.status='awaiting_approval'
                   AND m.approval_status='awaiting_approval'
                   AND m.review_held_at IS NOT NULL
               ) THEN -1
               -- Phone-only cards with completed first-party identity are
               -- otherwise trapped in intake research-deferred. Prioritize
               -- their bounded independent buyer search over generic leads;
               -- this is research priority, not contact/send eligibility.
               WHEN EXISTS (
                 SELECT 1 FROM crm_intake_trial_jobs t
                 JOIN crm_intake_research_jobs j ON j.customer_id=t.customer_id
                 WHERE t.customer_id=c.id
                   AND t.stage='card_phone_research_deferred'
                   AND t.outbox_id IS NULL AND j.status='done'
                   AND CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN
                     COALESCE(substring(ltrim(j.result_json::jsonb->>'official_evidence') from '^[+-]?[0-9]+')::numeric,0)>0
                     ELSE false END
               ) THEN 0
               {conversion_order}
               {prospect_order}
               WHEN EXISTS (
                 SELECT 1 FROM email_outbox m WHERE m.customer_id=c.id
                   AND m.status IN ('draft','awaiting_approval')
               ) THEN 1 ELSE 2 END,
             CASE
               WHEN LOWER(COALESCE(c.country,'')) IN (
                 '韩国','south korea','korea','马来西亚','malaysia','新加坡','singapore',
                 '越南','vietnam','viet nam','德国','germany','意大利','italy','法国','france',
                 '西班牙','spain','葡萄牙','portugal','荷兰','netherlands','比利时','belgium',
                 '波兰','poland','捷克','czech republic','czechia','罗马尼亚','romania',
                 '英国','united kingdom','uk','奥地利','austria','瑞士','switzerland',
                 '瑞典','sweden','芬兰','finland','丹麦','denmark','挪威','norway',
                 '爱尔兰','ireland','匈牙利','hungary','保加利亚','bulgaria','希腊','greece'
               ) THEN 0
               WHEN LOWER(COALESCE(c.country,'')) IN (
                 '印度','india','巴基斯坦','pakistan','孟加拉','bangladesh','斯里兰卡','sri lanka'
               ) THEN 2
               ELSE 1 END,
             c.created_at DESC NULLS LAST
           LIMIT 1"""
