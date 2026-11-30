"""Fixed PostgreSQL counterparts for original Intake recovery queries.
No runtime SQL translation. Only these named statements may be used.
"""

STRATEGIES=('requeue_korean_local_registry_strategy', 'requeue_korean_card_context_once', 'requeue_card_country_hint_once', 'requeue_unresearched_country_once', 'requeue_card_direct_site_once', 'requeue_card_fakeip_doh_once', 'requeue_alternate_domain_search', 'requeue_periodic_domain_refresh', 'requeue_official_403_www_recovery', 'requeue_official_sitemap_recovery', 'requeue_official_oversize_recovery', 'requeue_official_semantic_extraction_recovery', 'requeue_rendered_locale_footer_gap')
AUDIT_FIELDS=frozenset(('card_country_hint_research_retry', 'card_direct_site_research_retry', 'card_fakeip_doh_research_retry', 'countryless_official_research_retry', 'domain_alias_search_recovery', 'korean_card_context_query_recovery', 'korean_local_registry_query_recovery', 'legacy_domain_cooldown_recovery', 'official_oversize_research_recovery', 'official_rendered_footer_recovery', 'official_semantic_extraction_recovery', 'official_sitemap_403_recovery', 'official_www_403_recovery', 'periodic_official_domain_refresh'))
QUERIES={
    'requeue_korean_local_registry_strategy_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           JOIN crm_customer_intake i ON i.customer_id=c.id
             AND i.status='created_hold'
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND c.country IN ('韩国','South Korea','Korea',
                               'Republic of Korea','대한민국')
             AND COALESCE(trim(c.domain),'')=''
             AND c.source_primary='Customer Intake'
             AND COALESCE(c.merged_into,'')=''
             AND ( (c.excluded=1 AND c.status='待背调'
                    AND c.exclude_reason=%s)
                OR (c.excluded=0 AND c.status='待开发'
                    AND EXISTS(
                        SELECT 1 FROM change_log l
                        WHERE l.entity='crm_intake_trial_jobs'
                          AND l.entity_id=c.id
                          AND l.field='card_independent_website_recovery')))
             AND (i.notes ILIKE '%%名片%%' OR i.notes ILIKE '%%business card%%')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='korean_local_registry_query_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_korean_local_registry_strategy_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,
                   last_error='intake_korean_local_registry_retry',
                   updated_at=%s
               WHERE id=%s AND status='auto_deferred'
                 AND last_error='official_company_domain_unverified'""",
    '_korean_card_context_queries_0': """SELECT notes FROM crm_customer_intake
           WHERE customer_id=%s AND status='created_hold'
           ORDER BY created_at NULLS FIRST,id COLLATE "C" LIMIT 4""",
    'requeue_korean_card_context_once_0': """SELECT j.id,j.customer_id,c.name FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND c.country IN ('韩国','South Korea','Korea',
                               'Republic of Korea','대한민국')
             AND COALESCE(trim(c.domain),'')=''
             AND c.source_primary='Customer Intake'
             AND c.excluded=1 AND c.status='待背调'
             AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')=''
             AND EXISTS(SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                  AND l.field='korean_local_registry_query_recovery')
             AND NOT EXISTS(SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                  AND l.field='korean_card_context_query_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_korean_card_context_once_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,
                   last_error='intake_korean_card_context_retry',updated_at=%s
               WHERE id=%s AND status='auto_deferred'
                 AND last_error='official_company_domain_unverified'""",
    'requeue_alternate_domain_search_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=%s
             AND j.last_error='official_company_domain_unverified'
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='domain_alias_search_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_alternate_domain_search_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,
                   last_error='intake_domain_alias_retry',updated_at=%s
               WHERE id=%s AND status='needs_human'
                 AND last_error='official_company_domain_unverified'""",
    'requeue_periodic_domain_refresh_0': """SELECT j.id,j.customer_id,j.due_at FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND (j.due_at<=%s
                  OR (j.due_at>to_char(%s::timestamp+interval '2 days','YYYY-MM-DD HH24:MI:SS')
                      AND NOT EXISTS(
                         SELECT 1 FROM change_log l
                         WHERE l.entity='crm_intake_research_jobs'
                           AND l.entity_id=j.id
                           AND l.field='legacy_domain_cooldown_recovery')))
             AND (SELECT COUNT(*) FROM change_log l
                    WHERE l.entity='crm_intake_research_jobs'
                      AND l.entity_id=j.id
                      AND l.field='periodic_official_domain_refresh')<2
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
           ORDER BY j.due_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_periodic_domain_refresh_1': """UPDATE crm_intake_research_jobs SET status='retry',
               due_at=%s,last_error='intake_domain_periodic_retry',
               updated_at=%s WHERE id=%s AND status='auto_deferred'""",
    'requeue_card_country_hint_once_0': """SELECT j.id,j.customer_id,j.attempts
         FROM crm_intake_research_jobs j
         JOIN customers c ON c.id=j.customer_id
         WHERE j.status='needs_human' AND j.last_error='country_missing'
           AND j.attempts<%s
           AND trim(COALESCE(c.country,''))=''
           AND trim(COALESCE(c.domain,''))=''
           AND c.source_primary='Customer Intake'
           AND COALESCE(c.merged_into,'')=''
           AND ((c.excluded=1 AND c.status='待背调'
                 AND c.exclude_reason=%s)
             OR (c.excluded=0 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM change_log l
                   WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=c.id
                   AND l.field='card_independent_website_recovery')))
           AND NOT EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id AND l.field='card_country_hint_research_retry')
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
               WHERE e.customer_id=c.id AND
                 (e.sent_at IS NOT NULL OR e.smtp_message_id IS NOT NULL))
         ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_card_country_hint_once_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,last_error=%s,updated_at=%s
               WHERE id=%s AND status='needs_human'
                 AND last_error='country_missing' AND attempts<%s""",
    'requeue_unresearched_country_once_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
         JOIN customers c ON c.id=j.customer_id
         JOIN crm_customer_intake i ON i.id=j.intake_id
         WHERE j.status='needs_human' AND j.last_error='country_missing'
           AND j.attempts < %s AND i.status='created_hold'
           AND length(trim(COALESCE(c.name,'')))>=5
           AND trim(COALESCE(c.country,''))=''
           AND trim(COALESCE(c.domain,''))=''
           AND c.source_primary='Customer Intake'
           AND COALESCE(c.merged_into,'')=''
           AND ((c.excluded=1 AND c.status='待背调'
                 AND c.exclude_reason=%s)
             OR (c.excluded=0 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM change_log l
                   WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=c.id
                   AND l.field='card_independent_website_recovery')))
           AND NOT EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='countryless_official_research_retry')
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
               WHERE e.customer_id=c.id
                 AND (e.sent_at IS NOT NULL OR e.approved_at IS NOT NULL
                      OR e.scheduled_at IS NOT NULL
                      OR e.smtp_message_id IS NOT NULL))
         ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_unresearched_country_once_1': """UPDATE crm_intake_research_jobs
             SET status='retry',due_at=%s,last_error='countryless_official_research_v1',
                 updated_at=%s
             WHERE id=%s AND status='needs_human'
               AND last_error='country_missing' AND attempts<%s""",
    'requeue_card_direct_site_once_0': """SELECT j.id,j.customer_id,j.result_json
         FROM crm_intake_research_jobs j
         JOIN customers c ON c.id=j.customer_id
         WHERE j.status='needs_human' AND j.attempts>=%s
           AND j.last_error='official_company_domain_unverified'
           AND trim(COALESCE(c.country,''))=''
           AND trim(COALESCE(c.domain,''))=''
           AND c.source_primary='Customer Intake'
           AND COALESCE(c.merged_into,'')=''
           AND ((c.excluded=1 AND c.status='待背调'
                 AND c.exclude_reason=%s)
             OR (c.excluded=0 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM change_log l
                   WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=c.id
                   AND l.field='card_independent_website_recovery')))
           AND NOT EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id AND l.field='card_direct_site_research_retry')
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
               WHERE e.customer_id=c.id
                 AND (e.sent_at IS NOT NULL OR e.smtp_message_id IS NOT NULL))
         ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_card_direct_site_once_1': """UPDATE crm_intake_research_jobs
                SET status='retry',due_at=%s,last_error=%s,updated_at=%s
                WHERE id=%s AND status='needs_human'
                  AND last_error='official_company_domain_unverified'""",
    'requeue_card_fakeip_doh_once_0': """SELECT j.id,j.customer_id,j.result_json
         FROM crm_intake_research_jobs j JOIN customers c
           ON c.id=j.customer_id
         WHERE j.status='needs_human' AND j.attempts>=%s
           AND j.last_error='official_company_domain_unverified'
           AND trim(COALESCE(c.country,''))=''
           AND trim(COALESCE(c.domain,''))=''
           AND c.source_primary='Customer Intake'
           AND COALESCE(c.merged_into,'')=''
           AND ((c.excluded=1 AND c.status='待背调'
                 AND c.exclude_reason=%s)
             OR (c.excluded=0 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM change_log l
                   WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=c.id
                   AND l.field='card_independent_website_recovery')))
           AND EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='card_direct_site_research_retry')
           AND NOT EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='card_fakeip_doh_research_retry')
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
               WHERE e.customer_id=c.id
                 AND (e.sent_at IS NOT NULL OR e.smtp_message_id IS NOT NULL))
         ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_card_fakeip_doh_once_1': """UPDATE crm_intake_research_jobs
                SET status='retry',due_at=%s,last_error=%s,updated_at=%s
                WHERE id=%s AND status='needs_human'
                  AND last_error='official_company_domain_unverified'""",
    'requeue_official_403_www_recovery_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=%s
             AND j.last_error ILIKE '%%403%%'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs'
                  AND l.entity_id=j.id
                  AND l.field='official_www_403_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_official_403_www_recovery_1': """UPDATE crm_intake_research_jobs SET status='retry',due_at=%s,
               last_error='official_www_variant_research_retry',updated_at=%s
               WHERE id=%s AND status='needs_human' AND last_error ILIKE '%%403%%'""",
    'requeue_official_sitemap_recovery_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=%s
             AND j.last_error ILIKE '%%403%%'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(SELECT 1 FROM change_log l WHERE
                 l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='official_www_403_recovery')
             AND NOT EXISTS(SELECT 1 FROM change_log l WHERE
                 l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='official_sitemap_403_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_official_sitemap_recovery_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,
                   last_error='official_sitemap_subpage_retry',updated_at=%s
               WHERE id=%s AND status='needs_human'
                 AND last_error ILIKE '%%403%%'""",
    'requeue_official_oversize_recovery_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=%s
             AND j.last_error ILIKE '%%official document exceeds size cap%%'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id
                 AND l.field='official_oversize_research_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_official_oversize_recovery_1': """UPDATE crm_intake_research_jobs SET
                 status='retry',due_at=%s,last_error=%s,updated_at=%s
               WHERE id=%s AND status='needs_human'
                 AND last_error ILIKE '%%official document exceeds size cap%%'""",
    'requeue_official_semantic_extraction_recovery_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=%s
             AND j.last_error ILIKE '%%official document exceeds size cap%%'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(
               SELECT 1 FROM change_log l WHERE
                 l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id
                 AND l.field='official_oversize_research_recovery')
             AND NOT EXISTS(
               SELECT 1 FROM change_log l WHERE
                 l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id
                 AND l.field='official_semantic_extraction_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_official_semantic_extraction_recovery_1': """UPDATE crm_intake_research_jobs SET
                 status='retry',due_at=%s,last_error=%s,updated_at=%s
               WHERE id=%s AND status='needs_human'
                 AND last_error ILIKE '%%official document exceeds size cap%%'""",
    'requeue_rendered_locale_footer_gap_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=%s
             AND t.stage IN ('auto_deferred_no_contact',
                             'contact_research_pending')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.domain IS NOT NULL AND trim(c.domain)<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(
                SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs'
                  AND l.entity_id=j.id
                  AND l.field='official_locale_homepage_recovery')
             AND NOT EXISTS(
                SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs'
                  AND l.entity_id=j.id
                  AND l.field='official_rendered_footer_recovery')
             AND EXISTS(
                SELECT 1 FROM contacts hint
                WHERE hint.customer_id=j.customer_id
                  AND hint.email IS NOT NULL
                  AND hint.source ILIKE 'External Agent API:%%'
                  AND hint.verify_note='external_agent_unverified_needs_research'
                  AND hint.verify_result='待核验'
                  AND hint.is_do_not_send IN (0,1))
             AND NOT EXISTS(
                SELECT 1 FROM contacts verified
                WHERE verified.customer_id=j.customer_id
                  AND verified.email IS NOT NULL
                  AND verified.source ILIKE 'Agent官网研究:https://%%'
                  AND verified.verify_result='通过'
                  AND verified.email_mx=1)
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_rendered_locale_footer_gap_1': """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=%s,
               last_error='official_rendered_footer_retry',
               updated_at=%s WHERE id=%s AND status='done'""",
}
