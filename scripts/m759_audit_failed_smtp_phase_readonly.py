"""M759: read-only error evidence hints, never authorization to resend."""
from collections import Counter
import json
from m756_audit_production_mapping_readonly import ROOT,connect_readonly
CRM=ROOT/"server/data/lanjing_crm.db"
ALEX=ROOT.parent/"luoke-email-mcp/lanjing_outbox.db"

def classify_hint(error):
    if not error:return "no_error_detail"
    e=str(error).lower()
    if any(x in e for x in ("connect","dns","name resolution","network unreachable","connection refused")):
        return "connection_stage_hint_unverified"
    if any(x in e for x in ("authentication","login failed","auth failed")):
        return "auth_stage_hint_unverified"
    if any(x in e for x in ("data","smtp","timeout","socket","broken pipe","reset")):
        return "smtp_transaction_or_transport_unknown"
    return "unclassified_unknown"

def audit(crm=CRM,alex=ALEX):
    with connect_readonly(crm) as c,connect_readonly(alex) as a:
        failed=a.execute("""SELECT msgid,error,smtp_status,sent_at,last_attempt_at,
            recipient_results_json FROM outbox WHERE status='failed'""").fetchall()
        uncertain=c.execute("""SELECT email_mcp_msgid,smtp_message_id,status,
            smtp_status,approval_status FROM email_outbox
            WHERE status='delivery_unconfirmed'""").fetchall()
        failed_ids={r[0] for r in failed}
        hints=Counter(classify_hint(r[1]) for r in failed)
        return {"alex_failed_count":len(failed),
                "error_hints":dict(sorted(hints.items())),
                "failed_with_attempt_timestamp":sum(r[4] is not None for r in failed),
                "failed_with_sent_timestamp":sum(r[3] is not None for r in failed),
                "failed_with_recipient_result":sum(bool(r[5]) for r in failed),
                "crm_delivery_unconfirmed":len(uncertain),
                "uncertain_matching_failed_job":sum(r[0] in failed_ids for r in uncertain),
                "evidence_proven_pre_smtp":0,
                "evidence_proven_smtp_not_accepted":0,
                "safe_automatic_retry_count":0,
                "production_switch_ready":False,"can_send":False,"can_stop_4192":False,
                "blockers":["error_text_is_not_transport_phase_proof",
                            "independent_smtp_acceptance_evidence_missing",
                            "unknown_delivery_must_not_retry"]}
if __name__=="__main__":print(json.dumps(audit(),ensure_ascii=False,sort_keys=True))
