"""Isolated recorded purpose recovery; no seeding or draft/send authority."""
from copy import deepcopy
from postgres_qev_recovery import GRANTS as RECOVERY_GRANTS
from postgres_recipient_purpose_evidence import PurposeEvidence, READS
from postgres_qev_gate import PurposeRecoveryEvidence

AUDIT_COLUMNS=("entity","entity_id","field","old_value","new_value","actor","reason",
               "worker_run_id","evidence_json","changed_at")
GRANTS=deepcopy(RECOVERY_GRANTS)
for table,cols in READS.items():
    ops=GRANTS.setdefault(table,{})
    ops["SELECT"]=",".join(dict.fromkeys((ops.get("SELECT","")+","+cols).strip(",").split(",")))
GRANTS["contacts"]["UPDATE"]="verify_result,email_mx,verified_at,verify_note"
GRANTS["change_log"]["SELECT"]+=",old_value"
GRANTS["change_log"]["INSERT"]=",".join(AUDIT_COLUMNS)
GRANTS["crm_qev_mx_domains"]={"SELECT":"domain,mx_status,record_count,checked_at,valid_until"}
GRANTS["crm_qev_mx_audit"]={"SELECT":"email,domain,mx_status,checked_at"}


class PurposeWorkerPort(PurposeEvidence):
    def __init__(self,conn):
        super().__init__(conn,identity=PurposeRecoveryEvidence(conn))
        for table in ("change_log","crm_qev_mx_domains","crm_qev_mx_audit"):
            self._relation(table)

    def operator_rows(self,cid):
        return self._read("""SELECT actor,reason,field,new_value FROM change_log
           WHERE entity='contacts' AND entity_id=%s
             AND field IN ('is_do_not_send','verify_result','email')
             AND actor NOT IN
                ('lanjing_research_verifier','lanjing_parallel_person_verifier',
                 'lanjing_legacy_card_sync','lanjing_contact_dnd_reclass_v1',
                 'system','agent','lanjing_legacy_referral_worker',
                 'lanjing_intake_trial_worker')""",cid).fetchall()

    def operator_repair(self,cid,reason):
        return self._read("""SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=%s AND field='is_do_not_send'
            AND actor='lanjing_intake_trial_worker' AND reason=%s AND old_value='1' AND new_value='0'""",cid,reason).fetchone()

    def cached_mx(self,host,now,addr):
        return self._read("""SELECT d.checked_at FROM crm_qev_mx_domains d
            WHERE d.domain=%s AND d.mx_status='ok' AND d.record_count>0 AND d.valid_until>%s
            AND EXISTS(SELECT 1 FROM crm_qev_mx_audit a WHERE a.email=%s AND a.domain=d.domain
                AND a.mx_status='ok' AND a.checked_at>=d.checked_at)""",host,now,addr).fetchone()

    def apply_mx(self,contact,changes,pending_note):
        # CAS on the original contact, including source evidence used in the
        # decision. No address, role, DNC or QEV verdict update authority.
        return self._read("""UPDATE contacts SET verify_result=%s,email_mx=%s,verified_at=%s,verify_note=%s
            WHERE id=%s AND customer_id=%s AND email=%s AND verify_result='待核验'
              AND is_do_not_send=0 AND verify_note=%s
              AND source IS NOT DISTINCT FROM %s AND notes IS NOT DISTINCT FROM %s
              AND role IS NOT DISTINCT FROM %s AND role_class IS NOT DISTINCT FROM %s
              AND name IS NOT DISTINCT FROM %s AND email_type IS NOT DISTINCT FROM %s""",
            changes["verify_result"],changes["email_mx"],changes["verified_at"],changes["verify_note"],
            contact["id"],contact["customer_id"],contact["email"],pending_note,
            contact.get("source"),contact.get("notes"),contact.get("role"),contact.get("role_class"),
            contact.get("name"),contact.get("email_type")).rowcount

    def audit(self,record):
        if set(record)!=set(AUDIT_COLUMNS) or record["entity"]!="contacts" or record["actor"]!="lanjing_research_verifier" or record["field"] not in ("verify_result","email_mx","verified_at","verify_note"):
            raise ValueError("Unexpected purpose MX audit")
        self._read("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",
            *(record[k] for k in AUDIT_COLUMNS))
