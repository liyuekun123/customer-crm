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

SECOND_BATCH=('requeue_localized_weak_domain_candidate', 'requeue_short_company_name_site_path_recovery', 'requeue_country_tld_prior_candidate_once', 'requeue_false_korean_trade_day_type_once', 'requeue_late_enrichment_evidence', 'requeue_corrected_intake_inputs', 'requeue_exhausted_official_gateway_discovery', 'requeue_official_gateway_after_contact_gap', 'requeue_official_deep_navigation_after_gateway_gap', 'requeue_locale_footer_contact_gap', 'requeue_fake_ip_render_recovery', 'requeue_browser_startup_timeout_recovery', 'requeue_official_sector_evidence_gap', 'requeue_automatic_contact_refresh', 'requeue_imported_mailbox_evidence', 'requeue_imported_mailbox_sitemap_recovery', 'requeue_invalid_research_json')
STRATEGIES=tuple(k for k in ('requeue_wrong_country_official_domains', 'requeue_korean_local_registry_strategy', 'requeue_korean_card_context_once', 'requeue_corrected_intake_inputs', 'requeue_card_country_hint_once', 'requeue_unresearched_country_once', 'requeue_card_direct_site_once', 'requeue_card_fakeip_doh_once', 'requeue_late_enrichment_evidence', 'requeue_alternate_domain_search', 'requeue_localized_weak_domain_candidate', 'requeue_short_company_name_site_path_recovery', 'requeue_country_tld_prior_candidate_once', 'requeue_false_korean_trade_day_type_once', 'requeue_periodic_domain_refresh', 'requeue_official_403_www_recovery', 'requeue_official_sitemap_recovery', 'requeue_official_oversize_recovery', 'requeue_official_semantic_extraction_recovery', 'requeue_official_gateway_after_contact_gap', 'requeue_exhausted_official_gateway_discovery', 'requeue_official_deep_navigation_after_gateway_gap', 'requeue_imported_mailbox_evidence', 'requeue_imported_mailbox_sitemap_recovery', 'requeue_locale_footer_contact_gap', 'requeue_rendered_locale_footer_gap', 'requeue_fake_ip_render_recovery', 'requeue_browser_startup_timeout_recovery', 'requeue_official_sector_evidence_gap', 'requeue_invalid_research_json', 'requeue_automatic_contact_refresh') if k in STRATEGIES+SECOND_BATCH)
AUDIT_FIELDS= AUDIT_FIELDS | frozenset(('corrected_intake_inputs_recovery', 'country_tld_prior_candidate_recovery', 'exhausted_gateway_sitemap_recovery', 'fresh_intake_evidence_recovery', 'imported_mailbox_evidence_recovery', 'imported_mailbox_sitemap_recovery', 'invalid_research_json_recovery', 'korean_trade_day_type_false_positive_recovery', 'legacy_contact_cooldown_recovery', 'localized_weak_candidate_identity_recovery', 'official_chromium_startup_recovery', 'official_deep_navigation_recovery', 'official_fakeip_dns_recovery', 'official_gateway_navigation_recovery', 'official_locale_homepage_recovery', 'official_sector_catalogue_recovery', 'periodic_official_contact_refresh', 'short_name_deep_page_probe_recovery', 'source_evidence_recovery'))
QUERIES.update({
    'requeue_localized_weak_domain_candidate_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status IN ('auto_deferred','needs_human','evidence_exhausted')
             AND j.last_error='official_company_domain_unverified'
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND EXISTS(
                 SELECT 1 FROM jsonb_array_elements((CASE WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}'))='array' THEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}') WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}')) x) WHEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}')) END)) a,
                     jsonb_array_elements((CASE WHEN jsonb_typeof((a.value #> '{rejected}'))='array' THEN (a.value #> '{rejected}') WHEN jsonb_typeof((a.value #> '{rejected}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each((a.value #> '{rejected}')) x) WHEN (a.value #> '{rejected}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array((a.value #> '{rejected}')) END)) r
                 WHERE ((r.value #> '{reason}') #>> '{}')='weak_search_identity_match'
                   AND ((r.value #> '{url}') #>> '{}') ILIKE 'https://%%')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                   AND l.field='localized_weak_candidate_identity_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_localized_weak_domain_candidate_1': """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=%s,last_error='intake_localized_name_retry',
               updated_at=%s
               WHERE id=%s AND status IN
                   ('auto_deferred','needs_human','evidence_exhausted')
                 AND last_error='official_company_domain_unverified'""",
    'requeue_short_company_name_site_path_recovery_0': """SELECT j.id,j.customer_id,c.name
           FROM crm_intake_research_jobs j JOIN customers c
             ON c.id=j.customer_id
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')=''
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND EXISTS(
                 SELECT 1 FROM jsonb_array_elements((CASE WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}'))='array' THEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}') WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}')) x) WHEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{domain_resolution_attempts}')) END)) a,
                     jsonb_array_elements((CASE WHEN jsonb_typeof((a.value #> '{rejected}'))='array' THEN (a.value #> '{rejected}') WHEN jsonb_typeof((a.value #> '{rejected}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each((a.value #> '{rejected}')) x) WHEN (a.value #> '{rejected}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array((a.value #> '{rejected}')) END)) r
                 WHERE ((r.value #> '{reason}') #>> '{}') IN
                       ('official_site_unreadable','weak_search_identity_match')
                   AND ((r.value #> '{url}') #>> '{}') ILIKE 'https://%%')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='short_name_deep_page_probe_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_short_company_name_site_path_recovery_1': """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=%s,
               last_error='intake_short_name_deep_site_retry',updated_at=%s
               WHERE id=%s AND status='auto_deferred'
                 AND last_error='official_company_domain_unverified'""",
    'requeue_country_tld_prior_candidate_once_0': """SELECT j.id,j.customer_id,j.result_json,c.country
           FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')=''
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='short_name_deep_page_probe_recovery')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='country_tld_prior_candidate_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_country_tld_prior_candidate_once_1': """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=%s,
               last_error='intake_country_tld_prior_retry',updated_at=%s
               WHERE id=%s AND status='auto_deferred'
                 AND last_error='official_company_domain_unverified'""",
    'requeue_false_korean_trade_day_type_once_0': """SELECT j.id,j.customer_id,c.domain,c.profile_md
           FROM crm_intake_research_jobs j JOIN customers c
             ON c.id=j.customer_id
           WHERE j.status='done' AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND (((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings,0,company_type}') #>> '{}')='trader'
             AND c.country IN ('韩国','South Korea','Korea',
                               'Republic of Korea','대한민국')
             AND COALESCE(trim(c.domain),'')<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS (
                 SELECT 1 FROM email_outbox m WHERE m.customer_id=c.id)
             AND NOT EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='korean_trade_day_type_false_positive_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_false_korean_trade_day_type_once_1': """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=%s,
               last_error='korean_trade_day_type_reclassification',
               updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_late_enrichment_evidence_0': """SELECT j.id,j.customer_id,j.status,c.domain
           FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           LEFT JOIN crm_intake_trial_jobs t ON t.customer_id=c.id
           WHERE j.status IN ('done','auto_deferred','needs_human','evidence_exhausted')
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND (
                  (j.status IN ('auto_deferred','evidence_exhausted')
                   AND j.last_error='official_company_domain_unverified')
                  OR (j.status='needs_human'
                      AND j.last_error='official_company_domain_unverified')
                  OR (j.status='done' AND t.outbox_id IS NULL
                      AND t.last_error='official_contact_missing_or_suppressed')
             )
             AND (
                 EXISTS(
                    SELECT 1 FROM crm_customer_intake i
                    WHERE i.customer_id=j.customer_id
                      AND i.source='external_agent_enrichment'
                      AND i.status IN ('research_appended','contact_added')
                      AND i.created_at>j.updated_at
                      AND (CASE WHEN pg_input_is_valid(i.evidence_json,'jsonb') THEN 1 ELSE 0 END)=1
                      AND (CASE WHEN jsonb_typeof((CASE WHEN pg_input_is_valid(i.evidence_json,'jsonb') THEN i.evidence_json::jsonb ELSE NULL END))='array' THEN jsonb_array_length((CASE WHEN pg_input_is_valid(i.evidence_json,'jsonb') THEN i.evidence_json::jsonb ELSE NULL END)) ELSE 0 END)>0)
                 OR EXISTS(
                    SELECT 1 FROM crm_customer_intake i
                    JOIN change_log l
                      ON l.entity='crm_customer_intake'
                     AND l.entity_id=i.id
                     AND l.field='evidence_urls'
                    WHERE i.customer_id=j.customer_id
                      AND i.status='created_hold'
                      AND l.changed_at>j.updated_at)
             )
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_late_enrichment_evidence_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,
                   last_error='fresh_external_source_evidence',
                   updated_at=%s WHERE id=%s AND status=%s""",
    'requeue_corrected_intake_inputs_0': """SELECT j.id,j.customer_id,j.last_error,
                  CASE WHEN j.last_error='official_company_domain_unverified'
                    AND EXISTS(SELECT 1 FROM change_log l
                               WHERE l.entity='crm_customer_intake'
                                 AND l.entity_id=i.id AND l.field='evidence_urls'
                                 AND l.changed_at>=COALESCE(
                                   (SELECT MAX(started.changed_at) FROM change_log started
                                    WHERE started.entity='crm_intake_research_jobs'
                                      AND started.entity_id=j.id
                                      AND started.field='domain_resolution_started'),
                                   j.updated_at))
                    AND NOT EXISTS(SELECT 1 FROM change_log l
                                   WHERE l.entity='crm_intake_research_jobs'
                                     AND l.entity_id=j.id
                                     AND l.field='source_evidence_recovery')
                    THEN 'source_evidence_recovery'
                    ELSE 'corrected_intake_inputs_recovery' END recovery_field
           FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           JOIN crm_customer_intake i ON i.id=j.intake_id
           WHERE j.status='needs_human'
             AND j.last_error IN
               ('company_name_or_country_insufficient',
                'company_name_insufficient','country_missing',
                'official_company_domain_unverified')
             AND i.status='created_hold' AND c.excluded=1
             AND c.status='待背调' AND c.source_primary='Customer Intake'
             AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')=''
             AND (
               (
                 (COALESCE(TRIM(c.domain),'')<>'')
                 OR (
                   length(trim(COALESCE(c.name,'')))>=5
                   AND COALESCE(TRIM(c.country),'')<>''
                   AND (
                     (j.last_error='company_name_or_country_insufficient'
                      AND EXISTS(SELECT 1 FROM change_log l
                                 WHERE l.entity='customers' AND l.entity_id=c.id
                                   AND l.field IN ('name','country')
                                   AND l.changed_at>=j.updated_at))
                     OR (j.last_error='company_name_insufficient'
                         AND EXISTS(SELECT 1 FROM change_log l
                                    WHERE l.entity='customers' AND l.entity_id=c.id
                                      AND l.field='name' AND l.changed_at>=j.updated_at))
                     OR (j.last_error='country_missing'
                         AND EXISTS(SELECT 1 FROM change_log l
                                    WHERE l.entity='customers' AND l.entity_id=c.id
                                      AND l.field='country' AND l.changed_at>=j.updated_at))
                   )
                 )
               )
               AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                   AND l.field='corrected_intake_inputs_recovery')
               OR (
                 j.last_error='official_company_domain_unverified'
                 AND length(trim(COALESCE(c.name,'')))>=5
                 AND COALESCE(TRIM(c.country),'')<>''
                 AND (CASE WHEN pg_input_is_valid(i.evidence_json,'jsonb') THEN 1 ELSE 0 END)=1
                 AND (CASE WHEN jsonb_typeof((CASE WHEN pg_input_is_valid(i.evidence_json,'jsonb') THEN i.evidence_json::jsonb ELSE NULL END))='array' THEN jsonb_array_length((CASE WHEN pg_input_is_valid(i.evidence_json,'jsonb') THEN i.evidence_json::jsonb ELSE NULL END)) ELSE 0 END)>0
                 AND EXISTS(SELECT 1 FROM change_log l
                            WHERE l.entity='crm_customer_intake'
                              AND l.entity_id=i.id AND l.field='evidence_urls'
                              AND l.changed_at>=COALESCE(
                                (SELECT MAX(started.changed_at) FROM change_log started
                                 WHERE started.entity='crm_intake_research_jobs'
                                   AND started.entity_id=j.id
                                   AND started.field='domain_resolution_started'),
                                j.updated_at))
                 AND NOT EXISTS(SELECT 1 FROM change_log l
                                WHERE l.entity='crm_intake_research_jobs'
                                  AND l.entity_id=j.id
                                  AND l.field='source_evidence_recovery')
               )
             )
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_corrected_intake_inputs_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,last_error='new_intake_input_retry',
                   updated_at=%s
               WHERE id=%s AND status='needs_human' AND last_error=%s""",
    'requeue_exhausted_official_gateway_discovery_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=%s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND COALESCE((substring((((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_evidence}') #>> '{}') from '^\\s*[+-]?[0-9]+'))::numeric,0)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.domain IS NOT NULL AND trim(c.domain)<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                SELECT 1 FROM contacts ct WHERE ct.customer_id=j.customer_id
                  AND ct.email IS NOT NULL AND trim(ct.email)<>'')
             AND NOT EXISTS(
                SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                  AND l.field='exhausted_gateway_sitemap_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_exhausted_official_gateway_discovery_1': """UPDATE crm_intake_research_jobs SET status='retry',
               due_at=%s,last_error='intake_gateway_sitemap_retry',updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_official_gateway_after_contact_gap_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts BETWEEN 1 AND %s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND COALESCE((substring((((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_evidence}') #>> '{}') from '^\\s*[+-]?[0-9]+'))::numeric,0)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS (
                 SELECT 1 FROM contacts ct
                 WHERE ct.customer_id=j.customer_id
                   AND ct.email IS NOT NULL AND trim(ct.email)<>''
                   AND ct.source ILIKE 'Agent官网研究:https://%%')
             AND NOT EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_gateway_navigation_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_official_gateway_after_contact_gap_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,last_error=%s,
                   updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_official_deep_navigation_after_gateway_gap_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts=%s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND COALESCE((substring((((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_evidence}') #>> '{}') from '^\\s*[+-]?[0-9]+'))::numeric,0)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_gateway_navigation_recovery')
             AND NOT EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_deep_navigation_recovery')
             AND NOT EXISTS (
                 SELECT 1 FROM contacts ct
                 WHERE ct.customer_id=j.customer_id
                   AND ct.email IS NOT NULL AND trim(ct.email)<>''
                   AND ct.source ILIKE 'Agent官网研究:https://%%')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_official_deep_navigation_after_gateway_gap_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,last_error=%s,updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_locale_footer_contact_gap_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=%s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND COALESCE((substring((((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_evidence}') #>> '{}') from '^\\s*[+-]?[0-9]+'))::numeric,0)>0
             AND t.stage IN ('auto_deferred_no_contact',
                             'contact_research_pending','needs_human')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.domain IS NOT NULL AND trim(c.domain)<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS (
               SELECT 1 FROM jsonb_array_elements((CASE WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}'))='array' THEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}') WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}')) x) WHEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}')) END)) f
               WHERE TRUE
                 AND (
                   lower(((f.value #> '{site}') #>> '{}')) ILIKE 'https://%%/en/%%'
                   OR lower(((f.value #> '{site}') #>> '{}')) ILIKE 'https://%%/vi/%%'
                   OR lower(((f.value #> '{site}') #>> '{}')) ILIKE 'https://%%/fr/%%'
                   OR lower(((f.value #> '{site}') #>> '{}')) ILIKE 'https://%%/de/%%'
                   OR lower(((f.value #> '{site}') #>> '{}')) ILIKE 'https://%%/es/%%')
             )
             AND EXISTS (
               SELECT 1 FROM contacts hint
               WHERE hint.customer_id=j.customer_id
                 AND hint.email IS NOT NULL
                 AND hint.source ILIKE 'External Agent API:%%'
                 AND hint.verify_note='external_agent_unverified_needs_research'
                 AND hint.verify_result='待核验'
                 AND hint.is_do_not_send IN (0,1)
             )
             AND NOT EXISTS (
               SELECT 1 FROM contacts verified
               WHERE verified.customer_id=j.customer_id
                 AND verified.email IS NOT NULL
                 AND verified.source ILIKE 'Agent官网研究:https://%%'
                 AND verified.verify_result='通过' AND verified.email_mx=1
             )
             AND NOT EXISTS (
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id
                 AND l.field='official_locale_homepage_recovery'
             )
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_locale_footer_contact_gap_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,
                   last_error='official_locale_homepage_retry',
                   updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_fake_ip_render_recovery_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           WHERE j.status='done' AND j.attempts>=%s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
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
                   AND l.field='official_rendered_footer_recovery')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_fakeip_dns_recovery')
             AND EXISTS(
                 SELECT 1
                 FROM jsonb_array_elements((CASE WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}'))='array' THEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}') WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}')) x) WHEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}')) END)) a,
                      jsonb_array_elements((CASE WHEN jsonb_typeof((a.value #> '{rendered_browser_errors}'))='array' THEN (a.value #> '{rendered_browser_errors}') WHEN jsonb_typeof((a.value #> '{rendered_browser_errors}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each((a.value #> '{rendered_browser_errors}')) x) WHEN (a.value #> '{rendered_browser_errors}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array((a.value #> '{rendered_browser_errors}')) END)) e
                 WHERE ((e.value #> '{error}') #>> '{}')
                       ILIKE '%%non-public DNS address%%')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_fake_ip_render_recovery_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,
                   last_error='official_fakeip_doh_retry',updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_browser_startup_timeout_recovery_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           WHERE j.status='done' AND j.attempts>=%s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND t.stage IN ('auto_deferred_no_contact','contact_research_pending')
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
                   AND l.field='official_fakeip_dns_recovery')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_chromium_startup_recovery')
             AND EXISTS(
                 SELECT 1 FROM jsonb_array_elements((CASE WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}'))='array' THEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}') WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}')) x) WHEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{imported_mailbox_attempts}')) END)) a,
                     jsonb_array_elements((CASE WHEN jsonb_typeof((a.value #> '{rendered_browser_errors}'))='array' THEN (a.value #> '{rendered_browser_errors}') WHEN jsonb_typeof((a.value #> '{rendered_browser_errors}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each((a.value #> '{rendered_browser_errors}')) x) WHEN (a.value #> '{rendered_browser_errors}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array((a.value #> '{rendered_browser_errors}')) END)) e
                 WHERE ((e.value #> '{error}') #>> '{}')
                       ILIKE '%%isolated Chromium startup timeout%%')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_browser_startup_timeout_recovery_1': """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=%s,
               last_error='official_chromium_coldstart_retry',
               updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_official_sector_evidence_gap_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done'
             AND t.stage='needs_human'
             AND t.last_error='company_category_not_established'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND COALESCE(trim(c.domain),'')<>''
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND COALESCE((substring((((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_evidence}') #>> '{}') from '^\\s*[+-]?[0-9]+'))::numeric,0)>0
             AND EXISTS(
                 SELECT 1 FROM jsonb_array_elements((CASE WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}'))='array' THEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}') WHEN jsonb_typeof(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}'))='object' THEN (SELECT COALESCE(jsonb_agg(x.value),'[]'::jsonb) FROM jsonb_each(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}')) x) WHEN ((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_findings}')) END)) f
                 WHERE COALESCE((CASE WHEN jsonb_typeof((f.value #> '{product_matches}'))='array' THEN jsonb_array_length((f.value #> '{product_matches}')) ELSE 0 END),0)=0
                   AND COALESCE((CASE WHEN jsonb_typeof((f.value #> '{application_keywords}'))='array' THEN jsonb_array_length((f.value #> '{application_keywords}')) ELSE 0 END),0)=0)
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_sector_catalogue_recovery')
           ORDER BY j.updated_at DESC NULLS LAST,j.id COLLATE "C" LIMIT %s""",
    'requeue_official_sector_evidence_gap_1': """UPDATE crm_intake_research_jobs SET
                   status='retry',due_at=%s,
                   last_error='official_sector_catalogue_retry',
                   updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_automatic_contact_refresh_0': """SELECT j.id,j.customer_id,t.next_attempt_at FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE t.stage='auto_deferred_no_contact'
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND (t.next_attempt_at<=%s
                  OR (t.next_attempt_at>to_char(%s::timestamp+interval '2 days','YYYY-MM-DD HH24:MI:SS')
                      AND NOT EXISTS(
                          SELECT 1 FROM change_log l
                          WHERE l.entity='crm_intake_research_jobs'
                            AND l.entity_id=j.id
                            AND l.field='legacy_contact_cooldown_recovery')))
             AND (SELECT COUNT(*) FROM change_log l
                  WHERE l.entity='crm_intake_research_jobs'
                    AND l.entity_id=j.id
                    AND l.field='periodic_official_contact_refresh')<2
             AND j.status IN ('done','needs_human') AND j.attempts>=%s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND COALESCE((substring((((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_evidence}') #>> '{}') from '^\\s*[+-]?[0-9]+'))::numeric,0)>0
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS (
                 SELECT 1 FROM contacts ct WHERE ct.customer_id=j.customer_id
                 AND ct.email IS NOT NULL AND trim(ct.email)<>''
                 AND ct.source ILIKE 'Agent官网研究:https://%%')
           ORDER BY t.next_attempt_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_automatic_contact_refresh_1': """UPDATE crm_intake_research_jobs SET status='retry',
               due_at=%s,last_error='periodic_official_contact_refresh',
               updated_at=%s
               WHERE id=%s AND status IN ('done','needs_human')""",
    'requeue_automatic_contact_refresh_2': """UPDATE crm_intake_trial_jobs
               SET stage='contact_research_pending',
                   next_attempt_at=%s,updated_at=%s
               WHERE customer_id=%s AND stage='auto_deferred_no_contact'
                 AND last_error='official_contact_missing_or_suppressed'""",
    'requeue_imported_mailbox_evidence_0': """SELECT j.id AS job_id,j.customer_id,c.id,c.domain FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=%s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND COALESCE((substring((((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_evidence}') #>> '{}') from '^\\s*[+-]?[0-9]+'))::numeric,0)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS (
                 SELECT 1 FROM contacts hint
                 WHERE hint.customer_id=j.customer_id
                   AND hint.email IS NOT NULL
                   AND hint.source ILIKE 'External Agent API:%%'
                   AND hint.verify_note='external_agent_unverified_needs_research'
                   AND hint.verify_result='待核验'
                   AND hint.is_do_not_send IN (0,1))
             AND NOT EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='imported_mailbox_evidence_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_imported_mailbox_evidence_1': """SELECT 1 FROM contacts ct
               WHERE ct.customer_id=%s AND ct.email IS NOT NULL
                 AND ct.source ILIKE 'Agent官网研究:https://%%'
                 AND ct.verify_result NOT IN ('退信','无MX','语法非法','封禁')
               LIMIT 1""",
    'requeue_imported_mailbox_evidence_2': """UPDATE crm_intake_research_jobs SET status='retry',due_at=%s,
               last_error='imported_mailbox_official_confirmation',
               updated_at=%s WHERE id=%s AND status='done'""",
    'requeue_imported_mailbox_sitemap_recovery_0': """SELECT j.id AS job_id,j.customer_id,c.id,c.domain FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=%s
             AND (CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END)=1
             AND COALESCE((substring((((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb ELSE NULL END) #> '{official_evidence}') #>> '{}') from '^\\s*[+-]?[0-9]+'))::numeric,0)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS (SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='imported_mailbox_evidence_recovery')
             AND NOT EXISTS (SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='imported_mailbox_sitemap_recovery')
             AND NOT EXISTS (
                 SELECT 1 FROM contacts ct
                 WHERE ct.customer_id=j.customer_id
                   AND ct.email IS NOT NULL
                   AND ct.source ILIKE 'Agent官网研究:https://%%'
                   AND ct.verify_result NOT IN ('退信','无MX','语法非法','封禁'))
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT 100""",
    'requeue_imported_mailbox_sitemap_recovery_1': """UPDATE crm_intake_research_jobs SET status='retry',due_at=%s,
               last_error='imported_mailbox_sitemap_source_verification',
               updated_at=%s WHERE id=%s AND status='done'""",
    'requeue_invalid_research_json_0': """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done'
             AND COALESCE((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN 1 ELSE 0 END),0)=0
             AND length(j.result_json)>=%s
             AND t.stage='needs_human'
             AND t.last_error='company_category_not_established'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='invalid_research_json_recovery')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_invalid_research_json_1': """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=%s,
                   last_error='invalid_research_json_retry',updated_at=%s
               WHERE id=%s AND status='done'
                 AND COALESCE((CASE WHEN pg_input_is_valid(result_json,'jsonb') THEN 1 ELSE 0 END),0)=0""",
})

STRATEGIES=('requeue_wrong_country_official_domains',)+STRATEGIES
AUDIT_FIELDS= AUDIT_FIELDS | frozenset(('country_identity_conflict_autorepair',))
QUERIES.update({
    'requeue_wrong_country_official_domains_0': """SELECT c.id,c.name,c.country,c.domain,c.profile_md,
                  j.id job_id,j.result_json
           FROM customers c JOIN crm_intake_research_jobs j
             ON j.customer_id=c.id
           JOIN crm_intake_trial_jobs t ON t.customer_id=c.id
           WHERE c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=%s
             AND COALESCE(c.merged_into,'')=''
             AND COALESCE(trim(c.domain),'')<>''
             AND j.status='done'
             AND pg_input_is_valid(j.result_json,'jsonb')
             AND COALESCE((substring((CASE WHEN pg_input_is_valid(j.result_json,'jsonb') THEN j.result_json::jsonb END)->>'official_evidence' from '^[[:space:]]*[+-]?[0-9]+'))::numeric,0)>0
             AND t.stage='needs_human'
             AND t.last_error='company_category_not_established'
             AND t.outbox_id IS NULL
             AND strpos(COALESCE(c.profile_md,''),%s)>0
             AND NOT EXISTS(
                 SELECT 1 FROM contacts x WHERE x.customer_id=c.id)
             AND NOT EXISTS(
                 SELECT 1 FROM email_outbox m WHERE m.customer_id=c.id)
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='country_identity_conflict_autorepair')
           ORDER BY j.updated_at NULLS FIRST,j.id COLLATE "C" LIMIT %s""",
    'requeue_wrong_country_official_domains_1': """SELECT actor,new_value FROM change_log
               WHERE entity='customers' AND entity_id=%s
                 AND field='domain' ORDER BY id DESC LIMIT 1""",
    'requeue_wrong_country_official_domains_2': """UPDATE customers SET domain=NULL,profile_md=%s,updated_at=%s
               WHERE id=%s AND domain=%s AND excluded=1
                 AND status='待背调' AND source_primary='Customer Intake'
                 AND exclude_reason=%s AND COALESCE(merged_into,'')=''
                 AND NOT EXISTS(SELECT 1 FROM contacts x WHERE x.customer_id=customers.id)
                 AND NOT EXISTS(SELECT 1 FROM email_outbox m WHERE m.customer_id=customers.id)""",
    'requeue_wrong_country_official_domains_3': """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=%s,
               last_error='intake_domain_country_conflict_retry',updated_at=%s
               WHERE id=%s AND status='done'""",
    'requeue_wrong_country_official_domains_4': """UPDATE crm_intake_trial_jobs SET
               stage='auto_deferred_no_domain',
               last_error='company_category_not_established',
               next_attempt_at=%s,updated_at=%s
               WHERE customer_id=%s AND stage='needs_human'
                 AND outbox_id IS NULL""",
})
