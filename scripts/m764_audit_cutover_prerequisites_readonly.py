"""M764 fail-closed cutover prerequisites and rollback plan. No mutating actions."""
import json,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
import m751_audit_writer_entrypoints_readonly as M751
import m763_audit_legacy_runtime_fence_readonly as M763
REQUIRED=("explicit_owner_authorization","all_old_writers_runtime_attested",
          "loaded_code_hash_attested","shared_exclusive_fence_proven",
          "old_writer_stop_ack_verified","new_writer_isolated_until_cutover",
          "dual_account_credentials_bound","human_approval_enforced",
          "smtp_uncertain_reconciliation_complete","rollback_tested")
def evaluate(runtime,static,proofs=None):
    if not isinstance(runtime,dict) or not isinstance(static,dict):
        raise ValueError("Invalid evidence")
    # Only independently authenticated proof could satisfy these; caller cannot
    # promote a static diagnostic into an operational authorization.
    proofs=proofs or {}
    claims={key:bool(proofs.get(key) is True) for key in REQUIRED}
    static_ok=static.get("static_expected_gate_decorators_present") is True
    observed_services=runtime.get("services",{})
    services_ok=all(isinstance(observed_services.get(name),dict)
        and observed_services[name].get("health_known") is True
        and observed_services[name].get("process_count")==1
        for name in ("alex_4192","iris_4193"))
    blockers=[key for key in REQUIRED if not claims[key]]
    if not static_ok:blockers.append("static_writer_entrypoints_incomplete")
    if not services_ok:blockers.append("runtime_service_observation_incomplete")
    # A checklist cannot itself authenticate claims or grant a send/stop action.
    blockers+=["trusted_runtime_attestation_channel_missing",
               "no_mutating_cutover_action_in_this_module"]
    return {"phase":"m764_pre_cutover_gate","static_gate_coverage":static_ok,
            "runtime_services_observed":services_ok,
            "checklist_claims":claims,
            "proof_verification_implemented":False,
            "production_switch_ready":False,"can_send":False,"can_stop_4192":False,
            "rollback_plan":["keep_old_writers_running_until_exclusive_fence_attested",
              "do_not_enable_new_smtp_writer_without_authorized_cutover",
              "if_uncertain_freeze_new_claims_and_reconcile_independent_smtp_evidence",
              "restore_prior_authorized_service_configuration_only_under_owner_approval",
              "verify_both_account_health_and_pending_approval_queue_readonly"],
            "blockers":sorted(set(blockers)),
            "smtp_messages_sent":0,"crm_writes":0,"queue_writes":0}
def audit():
    return evaluate(M763.audit(),M751.audit())
if __name__=="__main__":
    if len(sys.argv)!=1:raise SystemExit(2)
    print(json.dumps(audit(),sort_keys=True))
