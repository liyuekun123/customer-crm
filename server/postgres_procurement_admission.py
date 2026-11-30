"""Isolated original procurement admission; no external calls or send authority."""
import os
from pathlib import Path
from contextlib import contextmanager
from postgres_qev_gate import ProcurementAdmissionEvidence, READS
from provider_audit_repository import ProviderAuditRepository
import lanjing_procurement_contact_research_service as PCR
import account_limit_config as LIMIT

ROLE=ProcurementAdmissionEvidence.role
# Only the original admission/context read paths and research scheduling writes.
# SELECT * on original contact, research and prospect-contact queries requires
# table-level reads; narrow these before production authorization.
GRANTS={t:{"SELECT":cols} for t,cols in READS.items()}
GRANTS.update({
    "customers":{"SELECT":None},
    "contacts":{"SELECT":None},
    "prospect_candidates":{"SELECT":"id,company_name,domain,website,country,crm_customer_id,discovery_status"},
    "prospect_contacts":{"SELECT":None},
    "prospect_evidence":{"SELECT":"id,candidate_id,evidence_type,source_url,source_title,raw_text,created_at"},
    "discovery_source_registry":{"SELECT":"id,source_type,source_name,entry_url,country,provider_type,is_enabled,is_public,source_only,priority"},
    "crm_customer_intake":{"SELECT":None},
    "crm_intake_research_jobs":{"SELECT":None},
    "crm_intake_trial_jobs":{"SELECT":None,"UPDATE":"stage,last_error,updated_at"},
    "crm_card_application_evidence":{"SELECT":None},
    "products":{"SELECT":"code"},
    "discovery_products":{"SELECT":"product_code,is_active"},
    "crm_qev_verifications":{"SELECT":None},
    "crm_qev_api_audit":{"SELECT":"id"},
    "crm_contact_recovery_jobs":{"SELECT":"customer_id,state"},
    "crm_procurement_research":{"SELECT":None,
        "INSERT":"customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at",
        "UPDATE":"version,status,next_due_at,last_error,updated_at"},
    "lanjing_manual_info_followup_requests":{"SELECT":"customer_id,requested_at,requested_by,mode,state,deadline_date"},
    "crm_manual_buyer_research":{"SELECT":"customer_id,last_requested_at,requested_by,research_call_limit,state,previous_research_attempts"},
    "tasks":{"SELECT":"customer_id,status,task_type,is_send,note,processing_state,next_worker_at,created_at"},
    "provider_call_audit":{"SELECT":"id,customer_id,task_name,status,provider_mode,model,started_at,finished_at,error,receipt_source,receipt_id,skill_routing_json"},
    "crm_users":{"SELECT":"id,status"},
    "approval_runtime_config":{"SELECT":"id,configured,payload"},
})
GRANTS["change_log"]["SELECT"]+=",changed_at"
# Candidate selected-customer execution grants. Never change verified email,
# DNC, MX, owner, approval or outbound state.
GRANTS["contacts"].update({
    "INSERT":"id,customer_id,name,role,role_class,email,email_type,is_primary,is_fallback,is_do_not_send,source,verify_result,verify_note,verified_at,email_mx,notes",
    "UPDATE":"name,role,role_class,notes"})
GRANTS["crm_procurement_research"]["UPDATE"]+=",attempt_count,queries_json,findings_json,covered_sources_json"
# Scheduler reads the original priority and capacity evidence. No email or
# WhatsApp write grant; only the original research recovery audit is writable.
GRANTS["crm_users"]["SELECT"]+=",display_name,role"
GRANTS["email_outbox"]["SELECT"]+=",approval_status,sales_owner_user_id"
GRANTS["whatsapp_outbox"]={"SELECT":"customer_id,approval_status,status"}
GRANTS["crm_contact_recovery_jobs"]["SELECT"]+=",id,research_attempts_at_start,created_at"
GRANTS["lanjing_generic_prewrite_reviews"]={"SELECT":"customer_id,state,deadline_date,started_at"}
GRANTS["lanjing_generic_draft_reviews"]={"SELECT":"customer_id,email_id,state,deadline_date,research_attempts,started_at"}
GRANTS["change_log"]["INSERT"]="entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at"




class BudgetConfig:
    """Read only the original configuration row, never approval operations."""
    def __init__(self,conn,evidence):
        if type(evidence) is not ProcurementAdmissionEvidence or evidence.conn is not conn:
            raise PermissionError("Procurement role required")
        self.conn=conn
        self.evidence=evidence
        evidence._check()
        row=conn.execute("SELECT configured,payload FROM approval_runtime_config WHERE id=1").fetchone()
        if row is None:raise RuntimeError("Missing procurement budget configuration")
        self._configured=bool(row[0])
        self._config=LIMIT.normalize(row[1]) if self._configured else None

    @contextmanager
    def snapshot(self):
        self.evidence._check()
        yield

    def configured(self):return self._configured
    def config(self):return self._config

def preflight_isolated(pool):
    """Check necessary grants and budget configuration before leasing the Worker."""
    if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE:
        raise PermissionError("Isolated procurement role required")
    from postgres_worker_preflight import missing_prerequisites
    with pool.transaction(read_only=True) as conn:
        ev=ProcurementAdmissionEvidence(conn)
        missing=missing_prerequisites(conn,"procurement_admission")
        if missing:raise PermissionError("Missing procurement admission privileges")
        BudgetConfig(conn,ev)

def budget_for_owner(conn,now,owner):
    evidence=ProcurementAdmissionEvidence(conn)
    repo=ProviderAuditRepository(conn,dialect="postgresql")
    config=PCR._procurement_budget_config(conn,store=BudgetConfig(conn,evidence))
    return PCR._provider_research_budget_from_config(conn,now,owner_user_id=owner,
        usage_breakdown=False,repository=repo,configuration=config)


def admit_selected(conn,customer_id,now,*,receipt_root=None):
    """Original selected-customer admission in a caller-owned transaction.

    Selection/claim/external research/result persistence are separate phases.
    A returned context is not a provider-call permission or reservation.
    """
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise PermissionError("Isolated procurement admission only")
    evidence=ProcurementAdmissionEvidence(conn)
    repo=ProviderAuditRepository(conn,dialect="postgresql")
    row=repo.row("post_customer",customer_id)
    if not row:raise ValueError("Selected customer missing")
    def budget(owner):
        return budget_for_owner(conn,now,owner)
    return PCR._admission_and_context(conn,dict(row),now,repository=repo,
        budget_for_owner=budget,
        receipt_root=receipt_root,evidence=evidence)

def install_result_guard(conn,*,owner):
    """Private offline DDL. The login cannot edit customer identity.
    Short NOWAIT contact fence prevents duplicate cross-customer inserts
    even from writers that do not participate in the procurement mutex.
    """
    from psycopg import sql
    from postgres_rehearsal_adapter import require_transaction
    require_transaction(conn)
    data,network=conn.execute("SELECT current_setting('data_directory'),inet_server_addr()").fetchone()
    root=Path(data).resolve().parent
    if (os.environ.get("CRM_TEST_MODE")!="1" or network is not None
        or root.parent!=Path("/tmp").resolve() or not root.name.startswith("crm-pg-rehearsal-")
        or not (root/"REHEARSAL_ONLY").is_file()):
        raise PermissionError("Private procurement rehearsal required")
    role=conn.execute("SELECT rolcanlogin,rolsuper,rolcreaterole,rolcreatedb,rolbypassrls FROM pg_roles WHERE rolname=%s",(owner,)).fetchone()
    if role is None or any(role):raise PermissionError("Restricted NOLOGIN owner required")
    ident=sql.Identifier(owner)
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA p3_prospect TO {}").format(ident))
    conn.execute(sql.SQL("GRANT SELECT(id),UPDATE(id) ON p3_prospect.customers TO {}").format(ident))
    conn.execute(sql.SQL("GRANT UPDATE ON p3_prospect.contacts TO {}").format(ident))
    body="""BEGIN
      IF session_user::text <> 'p3_procurement_admission'
        OR current_setting('transaction_read_only') <> 'off'
        OR current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'procurement guard denied' USING ERRCODE='42501';
      END IF;
      LOCK TABLE p3_prospect.contacts IN SHARE ROW EXCLUSIVE MODE NOWAIT;
      PERFORM id FROM p3_prospect.customers WHERE id=cid FOR UPDATE NOWAIT;
    END"""
    conn.execute(sql.SQL("CREATE FUNCTION p3_prospect.lock_procurement_result(cid text) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog,pg_temp AS {}").format(sql.Literal(body)))
    conn.execute(sql.SQL("ALTER FUNCTION p3_prospect.lock_procurement_result(text) OWNER TO {}").format(ident))
    conn.execute("REVOKE ALL ON FUNCTION p3_prospect.lock_procurement_result(text) FROM PUBLIC")
    conn.execute("GRANT EXECUTE ON FUNCTION p3_prospect.lock_procurement_result(text) TO p3_procurement_admission")
    # Fixture policy: an INSERT cannot manufacture a verified/primary
    # contact. Existing technical flags are not writable by this role.
    conn.execute("ALTER TABLE p3_prospect.contacts ENABLE ROW LEVEL SECURITY")
    conn.execute("CREATE POLICY procurement_read ON p3_prospect.contacts FOR SELECT TO p3_procurement_admission USING (true)")
    conn.execute("""CREATE POLICY procurement_pending_insert ON p3_prospect.contacts FOR INSERT TO p3_procurement_admission
        WITH CHECK (verify_result='待核验' AND verified_at IS NULL AND email_mx IS NULL
          AND is_primary=0 AND is_fallback=0 AND is_do_not_send=0)""")
    conn.execute("""CREATE POLICY procurement_enrich ON p3_prospect.contacts FOR UPDATE TO p3_procurement_admission
        USING (is_do_not_send=0) WITH CHECK (is_do_not_send=0)""")


class ResultRepository(ProviderAuditRepository):
    """Reuse original persistence with shared IDs and a narrow identity lock."""
    def __init__(self,conn):
        ProcurementAdmissionEvidence(conn)._check()
        super().__init__(conn,dialect="postgresql")
        from postgres_display_ids import next_display_id
        self.id_allocator=lambda entity:int(next_display_id(conn,entity).split("-",1)[1])

    def _lookup(self,key,*args):
        if key=="research_result_identity":
            self.conn.execute("SELECT p3_prospect.lock_procurement_result(%s)",args)
            return self.conn.execute("SELECT name,domain,merged_into,owner_user_id,excluded FROM customers WHERE id=%s",args)
        cur=super()._lookup(key,*args)
        if key=="research_finish" and cur.rowcount!=1:
            raise RuntimeError("Procurement running record changed")
        return cur


def _execution_preflight(pool,search_fn,fetch_fn,provider_fn,provider_fixture=None):
    from database_engine_config import selected_engine
    if selected_engine()!="postgresql" or not all(callable(x) for x in (search_fn,fetch_fn)):
        raise PermissionError("Explicit isolated research transports required")
    if provider_fixture is not None:
        from postgres_recovery_provider import Fixture
        from postgres_provider_audit import ROLE as AUDIT_ROLE
        if (provider_fn is not None or type(provider_fixture) is not Fixture or
            provider_fixture.root!=pool.root or provider_fixture.audit_pool.root!=pool.root or provider_fixture.audit_pool.role!=AUDIT_ROLE):
            raise PermissionError("Explicit same-cluster procurement Provider fixture required")
    elif not callable(provider_fn):
        raise PermissionError("Explicit isolated Provider required")
    preflight_isolated(pool)
    with pool.transaction(read_only=True) as c:
        for name in ("lock_procurement_result(text)","allocate_display_id(text)"):
            if not c.execute("SELECT COALESCE(has_function_privilege(current_user,to_regprocedure(%s)::oid,'EXECUTE'),false)",("p3_prospect."+name,)).fetchone()[0]:
                raise PermissionError("Missing procurement result function")

def run_selected_isolated(pool,customer_id,now,*,search_fn,fetch_fn,provider_fn=None,receipt_root=None,provider_fixture=None):
    """Selected original research path with explicit isolated transports."""
    _execution_preflight(pool,search_fn,fetch_fn,provider_fn,provider_fixture)
    with pool.procurement_worker_session() as session:
        if session is None:return {"action":"worker_busy","sent":False}
        return _run_selected(session,customer_id,now,search_fn=search_fn,fetch_fn=fetch_fn,
                             provider_fn=provider_fn,receipt_root=receipt_root,provider_fixture=provider_fixture)


def _run_selected(session,customer_id,now,*,search_fn,fetch_fn,provider_fn,receipt_root,provider_fixture=None):
    import procurement_schedule_policy as SCHED
    with session.transaction() as c:
        repo=ResultRepository(c)
        row=repo.row("post_customer",customer_id)
        if not row:raise ValueError("Selected customer missing")
        customer=dict(row)
        previous=repo.row("procurement_row",customer_id)
        if previous and previous["status"] in ("running","result_review"):
            return {"action":"requires_reconciliation","sent":False}
        early,manual,context=admit_selected(c,customer_id,now,receipt_root=receipt_root)
    if early is not None:return early
    original_name=customer["name"]
    if PCR.RESEARCH_CONTEXT.suspicious_name(original_name):
        # Preserve original identity resolution before any search/claim.
        identity=PCR._resolve_official_identity(customer,fetch_fn=fetch_fn)
        if identity.get("status")!="official_alias_for_research":
            with session.transaction() as c:
                repo=ResultRepository(c)
                live=repo.row("research_result_identity",customer_id)
                if not live or any(live[k]!=customer.get(k) for k in ("name","domain","owner_user_id","excluded")) or live["merged_into"]:
                    return {"action":"superseded","sent":False}
                old=repo.row("research_attempt_count",customer_id)
                repo._lookup("research_identity_hold",customer_id,PCR.VERSION,int(old["attempt_count"]) if old else 0,SCHED.next_day(now),"identity_presearch:"+str(identity.get("reason") or "unresolved"),now,PCR.now_str())
            return {"action":"identity_hold","customer_id":customer_id,"sent":False,"provider_called":False}
        customer["research_aliases"]=[identity["name"]]
        customer["name"]=identity["name"]
        context["official_identity"]=identity
        context["public_company"]["name"]=identity["name"]
        context["public_company"]["stored_name"]=original_name
        context["existing_source_urls"]=[identity["url"]]+[u for u in context["existing_source_urls"] if u!=identity["url"]]
    # The shared budget mutex spans short transactions and mock research,
    # never a DB write transaction during network-shaped work.
    with session.procurement_budget_lock(session._conn) as acquired:
        if not acquired:return {"action":"worker_busy","sent":False}
        with session.transaction() as c:
            repo=ResultRepository(c)
            budget=SCHED.reserve_budget(budget_for_owner(c,now,customer.get("owner_user_id")),manual)
            if not budget["eligible"]:
                SCHED.defer(c,customer_id,now,budget["reason"],SCHED.next_day(now),repository=repo)
                return {"action":"deferred","provider_budget":budget,"sent":False}
            attempts=PCR._start_research_record(c,customer,original_name,now,repository=repo)
            if attempts is None:return {"action":"superseded","sent":False}
        completed_report=False
        if provider_fixture is not None:
            from postgres_procurement_provider import generate
            def provider_fn(payload):
                nonlocal completed_report
                report=generate(provider_fixture,session,customer,original_name,attempts+1,now,payload)
                completed_report=True
                return report
        token=LIMIT.PROCUREMENT_OWNER.set(customer.get("owner_user_id"))
        try:
            result=PCR.investigate(customer,search_fn=search_fn,fetch_fn=fetch_fn,provider_fn=provider_fn,ai_allowed=budget["eligible"],research_context=context)
        finally:LIMIT.PROCUREMENT_OWNER.reset(token)
        # The original investigator can catch a source-processing error after
        # receiving a model result. Never turn that already-paid attempt into
        # a new automatic request just because source validation failed.
        if completed_report and result.get("ai_fallback_status")!="completed":
            result={**result,"ai_fallback_status":"result_uncertain"}
        if provider_fixture is not None and result.get("ai_fallback_status")=="completed":
            from postgres_procurement_provider import save_checkpoint
            save_checkpoint(provider_fixture,customer,original_name,attempts+1,now,result,manual,budget,context)
        return _persist_selected(session,customer,original_name,result,attempts,now,manual,budget,context)


def _persist_selected(session,customer,original_name,result,attempts,now,manual,budget,context,*,recovered=False):
    customer_id=customer["id"]
    with session.transaction() as c:
        repo=ResultRepository(c)
        # Preserve original lock order: shared research, identity, running row.
        c.execute("SELECT pg_advisory_xact_lock(76431004)")
        repo.row("research_result_identity",customer_id)
        record=c.execute("SELECT status,version,attempt_count,updated_at FROM crm_procurement_research WHERE customer_id=%s FOR UPDATE",(customer_id,)).fetchone()
        if not record or tuple(record)!=("running",PCR.VERSION,attempts+1,now):
            raise RuntimeError("Procurement running record changed")
        outcome=PCR._persist_research_result(c,customer,original_name,result,attempts,now,manual,budget,context,repository=repo)
        if recovered:
            import services as AUDIT
            AUDIT.log_change(c,"customers",customer_id,"procurement_research_recovery","running",outcome["action"],
                actor="procurement_scheduler",reason="completed_checkpoint_reused; no new provider call",write_row=repo.audit_row)
        return outcome


def _resume_completed(session,fixture):
    """Resume only a fully checkpointed source-verified business result."""
    from postgres_procurement_provider import load_checkpoint
    if fixture is None:return []
    with session.transaction(read_only=True) as c:
        rows=c.execute("""SELECT r.customer_id,r.attempt_count,r.updated_at,c.owner_user_id
            FROM crm_procurement_research r JOIN customers c ON c.id=r.customer_id
            WHERE r.status='running' ORDER BY r.customer_id""").fetchall()
    recovered=[]
    for cid,attempt,stamp,owner in rows:
        try:
            saved=load_checkpoint(fixture,cid,owner,attempt,stamp)
        except (OSError,ValueError,KeyError,TypeError,RuntimeError):
            # No reexecution even if the saved result is incomplete.
            continue
        if saved is None:continue
        outcome=_persist_selected(session,saved["customer"],saved["original_name"],saved["result"],
            attempt-1,stamp,saved["manual"],saved["budget"],saved["context"],recovered=True)
        recovered.append({"customer_id":cid,"reason":"completed_checkpoint_reused",
            "result":outcome["action"],"provider_called":False})
    return recovered


def _automatic_inputs(conn,now,repo):
    """Original scheduler inputs in one repeatable-read snapshot."""
    from approval_repository import PostgresApprovalRepository
    import prospect_procurement_first_v3 as STAGE
    import prospect_post_promotion_v3 as POST
    import lanjing_intake_dependency_recovery as DEP
    store=PostgresApprovalRepository(conn)
    config=PCR._procurement_budget_config(conn,store=store)
    eligible=PCR._selection_eligible_owners(per_owner=config[1],
        accounts=lambda:LIMIT.accounts(conn,repository=repo),
        budget_for_owner=lambda owner:PCR._provider_research_budget_from_config(conn,now,
            owner_user_id=owner,usage_breakdown=False,repository=repo,configuration=config))
    capacity=PCR._selection_capacity_owners(conn,eligible,post_enabled=POST.enabled(),repository=store)
    return dict(eligible=eligible,capacity_owners=capacity,
        receipt_column="receipt_source" in {r[1] for r in repo.rows("provider_audit_fields")},
        stage_enabled=STAGE.enabled(),post_enabled=POST.enabled(),dependency_enabled=DEP.enabled())


def _recover_startup(session,now):
    """Original recovery for proven outcomes; quarantine unproven execution.

    A complete checkpoint is recovered before this path; absence of an
    audit or checkpoint is NOT proof of no execution.
    """
    import procurement_schedule_policy as SCHED
    import provider_efficiency_guard as EFF
    import services as AUDIT
    with session.transaction() as c:
        repo=ResultRepository(c)
        held=[]
        for r in repo.rows("schedule_interrupted"):
            cid=r["customer_id"]
            calls=[a for a in EFF.audit_rows(c,since=r["updated_at"],task_name="discover_procurement_contacts_v1",repository=repo)
                   if a["customer_id"]==cid]
            complete=any(a["status"]=="completed" and a.get("receipt_id") for a in calls)
            # A completed audit is handled by the original receipt-review
            # path. Only explicitly no-execution audits can requeue here.
            no_call=bool(calls) and all(a["status"] in ("quota_exhausted","quota_paused","deduplicated_no_call","provider_quota_wait")
                and a.get("receipt_source") in PCR.NO_NEW_PROVIDER_EXECUTION_SOURCES for a in calls)
            if complete or no_call:continue
            reason="interrupted_execution_requires_reconciliation"
            repo._lookup("schedule_review_receipt",reason,now,cid)
            AUDIT.log_change(c,"customers",cid,"procurement_research_recovery","running","result_review",
                actor="procurement_scheduler",reason=reason,write_row=repo.audit_row)
            held.append({"customer_id":cid,"reason":reason,"next_due_at":None})
        recovered,released=PCR._recover_worker_startup(c,now,repository=repo,
            budget_for_owner=lambda owner:budget_for_owner(c,now,owner))
        return held+recovered,released


def run_batch_isolated(pool,*,limit=1,search_fn,fetch_fn,provider_fn=None,current=None,receipt_root=None,provider_fixture=None):
    """Original bounded batch on one authenticated isolated Worker lease."""
    _execution_preflight(pool,search_fn,fetch_fn,provider_fn,provider_fixture)
    import company_runtime_scope as SCOPE
    if SCOPE.active_company()!="LANJING":
        return {"action":"wrong_company","researched":0,"sent":False}
    now=str(current or PCR.now_str())
    with pool.procurement_worker_session() as session:
        if session is None:return {"ok":True,"action":"worker_busy","researched":0,"sent":False}
        resumed=_resume_completed(session,provider_fixture)
        recovered,released=_recover_startup(session,now)
        recovered=resumed+recovered
        items=[]
        for _ in range(max(1,min(int(limit),2))):
            with session.transaction(read_only=True) as c:
                repo=ProviderAuditRepository(c,dialect="postgresql")
                row=PCR._select_customer(c,now,repository=repo,automatic_inputs=lambda:_automatic_inputs(c,now,repo))
                cid=row["id"] if row else None
            item=(_run_selected(session,cid,now,search_fn=search_fn,fetch_fn=fetch_fn,
                provider_fn=provider_fn,receipt_root=receipt_root,provider_fixture=provider_fixture) if cid else
                {"action":"idle","research_only":True,"sent":False})
            items.append(item)
            if item["action"]=="idle":break
        return {"ok":True,"version":PCR.VERSION,"researched":sum(x["action"] not in ("idle","wrong_company") for x in items),
            "results":items,"startup_recovery":recovered,"released_reservations":released,"sent":False,"outbound_created":False}
