"""Isolated original procurement admission; no external calls or send authority."""
import os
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
        store=BudgetConfig(conn,evidence)
        config=PCR._procurement_budget_config(conn,store=store)
        return PCR._provider_research_budget_from_config(conn,now,owner_user_id=owner,
            usage_breakdown=False,repository=repo,configuration=config)
    return PCR._admission_and_context(conn,dict(row),now,repository=repo,
        budget_for_owner=budget,
        receipt_root=receipt_root,evidence=evidence)
