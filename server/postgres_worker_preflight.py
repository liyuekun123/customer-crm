"""Read-only prerequisite inventory for the original worker entrypoints.

This is a blocker diagnostic, not an authorization or readiness decision.
It never grants privileges, changes session identity or reads business rows.
Additional evidence, lifecycle and transaction contracts must be validated
before either worker can be enabled.
"""
from postgres_rehearsal_adapter import require_transaction


# Necessary operations from the existing worker ports. None means a full
# table read (the original SELECT *). Column lists are not proposed grants.
REQUIREMENTS={
    "qev":(
        ("crm_qev_verifications","SELECT",None),
        ("crm_qev_verifications","UPDATE",("status","updated_at","attempts")),
        ("crm_qev_verifications","INSERT",("email","status","updated_at","next_due_at")),
        ("crm_qev_api_audit","SELECT",("id","email","result","reason","requested_at","status_code")),
        ("crm_qev_api_audit","INSERT",("email","requested_at","result")),
        ("crm_qev_api_audit","UPDATE",("result","reason","status_code")),
        ("crm_qev_api_evidence","SELECT",("audit_id","provider_verdict","technical_error","completed_at")),
        ("crm_qev_api_evidence","INSERT",("audit_id","provider_verdict","technical_error","completed_at")),
        ("crm_qev_mx_domains","SELECT",("domain","mx_status","record_count","valid_until")),
        ("crm_qev_mx_domains","INSERT",("domain","mx_status","record_count","checked_at","valid_until")),
        ("crm_qev_mx_domains","UPDATE",("mx_status","record_count","checked_at","valid_until")),
        ("crm_qev_mx_audit","INSERT",("email","domain","checked_at","mx_status","source","provider_skipped")),
        ("crm_intake_trial_jobs","SELECT",("customer_id","contact_id","stage","outbox_id","last_error")),
    ),
    "procurement":(
        ("approval_runtime_config","SELECT",("id","configured","payload")),
        ("provider_call_audit","SELECT",("id","task_name","started_at","customer_id","skill_routing_json")),
        ("crm_procurement_research","SELECT",("customer_id","status","attempt_count","next_due_at","updated_at")),
        ("crm_procurement_research","INSERT",("customer_id","status","attempt_count")),
        ("crm_procurement_research","UPDATE",("status","attempt_count","updated_at")),
        ("contacts","SELECT",None),
    ),
}


def missing_prerequisites(conn,worker):
    require_transaction(conn)
    if worker=="qev_gate":
        # Narrow gate contract, not full QEV Worker readiness.
        from postgres_qev_gate import READS
        requirements=(
            ("crm_qev_verifications","SELECT",None),
            ("crm_qev_verifications","INSERT",("email","status","next_due_at","updated_at","reason","checked_at")),
            ("crm_qev_verifications","UPDATE",("status","next_due_at","updated_at","reason","checked_at")),
            ("crm_qev_api_audit","SELECT",("id","email","result","reason","requested_at","status_code")),
            ("crm_qev_api_evidence","SELECT",("audit_id","provider_verdict","technical_error","completed_at")),
            *((table,"SELECT",tuple(cols.split(","))) for table,cols in READS.items()),
        )
    elif worker=="intake_research_result":
        from postgres_intake_research_result import GRANTS
        requirements=tuple((table,op,tuple(cols.split(",")) if cols else None) for table,ops in GRANTS.items() for op,cols in ops.items())
    elif worker=="intake_research_claim":
        from postgres_intake_research_claim import GRANTS
        requirements=tuple((table,op,tuple(cols.split(",")) if cols else None) for table,ops in GRANTS.items() for op,cols in ops.items())
    elif worker=="intake_dependency":
        from postgres_intake_dependency import GRANTS
        requirements=tuple((table,op,tuple(cols.split(",")) if cols else None) for table,ops in GRANTS.items() for op,cols in ops.items())
    elif worker=="first_touch_dependency":
        from postgres_first_touch_dependency import GRANTS
        requirements=tuple((table,op,tuple(cols.split(",")) if cols else None) for table,ops in GRANTS.items() for op,cols in ops.items())
    elif worker=="qev_recovery":
        from postgres_qev_recovery import GRANTS
        requirements=tuple((table,operation,tuple(cols.split(",")) if cols else None)
            for table,ops in GRANTS.items() for operation,cols in ops.items())
    elif worker in ("qev_purpose_worker","qev_purpose_seed"):
        if worker=="qev_purpose_seed":
            from postgres_recipient_purpose_seed import GRANTS
        else:
            from postgres_recipient_purpose_worker import GRANTS
        requirements=tuple((table,operation,tuple(cols.split(",")) if cols else None)
            for table,ops in GRANTS.items() for operation,cols in ops.items())
        if conn.execute("SELECT pg_catalog.to_regclass('personal_email_immediate_intents')").fetchone()[0] is not None:
            requirements+=(("personal_email_immediate_intents","SELECT",("email_id",)),)
    elif worker in ("qev_draft_claim","qev_draft_swap","ordinary_first_touch_claim"):
        if worker=="qev_draft_swap":
            from postgres_recovery_draft_swap import GRANTS
        else:
            from postgres_recovery_draft_claim import GRANTS
        requirements=tuple((table,operation,tuple(cols.split(",")) if cols else None)
            for table,ops in GRANTS.items() for operation,cols in ops.items())
        if not conn.execute("SELECT COALESCE(pg_catalog.has_function_privilege(current_user, pg_catalog.to_regprocedure('p3_prospect.lock_approval_runtime()')::oid, 'EXECUTE'),false)").fetchone()[0]:
            return [("lock_approval_runtime","EXECUTE",None)]
        if worker=="qev_draft_swap" and not conn.execute("SELECT COALESCE(pg_catalog.has_function_privilege(current_user,pg_catalog.to_regprocedure('p3_prospect.allocate_display_id(text)')::oid,'EXECUTE'),false)").fetchone()[0]:
            return [("allocate_display_id","EXECUTE",None)]
        if worker=="ordinary_first_touch_claim" and not conn.execute("SELECT COALESCE(pg_catalog.has_function_privilege(current_user,pg_catalog.to_regprocedure('p3_prospect.claim_ordinary_first_touch(text,text,text,text,jsonb)')::oid,'EXECUTE'),false)").fetchone()[0]:
            return [("claim_ordinary_first_touch","EXECUTE",None)]
        if worker in ("qev_draft_swap","ordinary_first_touch_claim") and not conn.execute("SELECT COALESCE(pg_catalog.has_function_privilege(current_user,pg_catalog.to_regprocedure('p3_prospect.lock_recovery_writer_facts()')::oid,'EXECUTE'),false)").fetchone()[0]:
            return [("lock_recovery_writer_facts","EXECUTE",None)]
        if conn.execute("SELECT pg_catalog.to_regclass('personal_email_immediate_intents')").fetchone()[0] is not None:
            requirements+=(("personal_email_immediate_intents","SELECT",("email_id",)),)
    elif worker=="procurement_admission":
        from postgres_procurement_admission import GRANTS
        requirements=tuple((table,op,tuple(cols.split(",")) if cols else None)
            for table,ops in GRANTS.items() for op,cols in ops.items())
    elif worker=="provider_audit":
        from postgres_provider_audit import GRANTS
        requirements=tuple((t,op,tuple(cols.split(","))) for t,ops in GRANTS.items() for op,cols in ops.items())
    elif worker=="qev_writer_context":
        from postgres_commercial_context import READS
        from postgres_recovery_draft_preflight import GRANTS
        requirements=tuple((t,"SELECT",tuple(cols.split(",")) if cols else None) for mapping in (GRANTS,READS) for t,cols in mapping.items())
    elif worker in ("qev_draft_reader","qev_prewrite"):
        from postgres_recovery_draft_preflight import GRANTS, PREWRITE_WRITES
        requirements=tuple((table,"SELECT",tuple(cols.split(",")) if cols else None) for table,cols in GRANTS.items())
        if worker=="qev_prewrite":
            requirements+=tuple(("lanjing_generic_prewrite_reviews",op,tuple(cols.split(","))) for op,cols in PREWRITE_WRITES.items())
        if conn.execute("SELECT pg_catalog.to_regclass('personal_email_immediate_intents')").fetchone()[0] is not None:
            requirements+=(("personal_email_immediate_intents","SELECT",("email_id",)),)
    elif worker=="qev_purpose_source":
        from postgres_recipient_purpose_evidence import READS
        requirements=tuple((table,"SELECT",tuple(cols.split(","))) for table,cols in READS.items())
        if conn.execute("SELECT pg_catalog.to_regclass('personal_email_immediate_intents')").fetchone()[0] is not None:
            requirements+=(("personal_email_immediate_intents","SELECT",("email_id",)),)
    elif worker=="qev_worker":
        # Additional columns used by the original paid-result and MX paths.
        requirements=REQUIREMENTS["qev"]+(
            ("crm_qev_verifications","UPDATE",("verdict","reason","safe_to_send","accept_all","role_email","disposable","suggestion","checked_at","valid_until","next_due_at","last_error")),
            ("crm_qev_api_evidence","SELECT",("safe_to_send","accept_all","role_email","disposable","provider_reason")),
            ("crm_qev_api_evidence","INSERT",("safe_to_send","accept_all","role_email","disposable","provider_reason")),
            ("crm_qev_mx_domains","SELECT",("checked_at",)),
        )
    elif worker in REQUIREMENTS:
        requirements=REQUIREMENTS[worker]
    else:
        raise ValueError("Unknown worker prerequisite inventory")
    identity=conn.execute("SELECT session_user::text,current_user::text,current_setting('transaction_read_only')").fetchone()
    if identity[0]!=identity[1] or identity[2]!="on":
        raise RuntimeError("Worker prerequisite inventory requires an unchanged read-only session")
    missing=[]
    for table,operation,columns in requirements:
        oid=conn.execute("SELECT pg_catalog.to_regclass(%s)::oid",(table,)).fetchone()[0]
        if oid is None:
            missing.append((table,"MISSING_RELATION",None))
            continue
        if columns is None:
            if not conn.execute("SELECT pg_catalog.has_table_privilege(%s::oid,%s)",(oid,operation)).fetchone()[0]:
                missing.append((table,operation,None))
            continue
        for column in columns:
            att=conn.execute("SELECT attnum FROM pg_catalog.pg_attribute WHERE attrelid=%s::oid AND attname=%s AND attnum>0 AND NOT attisdropped",(oid,column)).fetchone()
            if not att:
                missing.append((table,"MISSING_COLUMN",column))
            elif not conn.execute("SELECT pg_catalog.has_column_privilege(%s::oid,%s::smallint,%s)",(oid,att[0],operation)).fetchone()[0]:
                missing.append((table,operation,column))
    return missing
