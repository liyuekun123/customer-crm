"""Synthetic bounded recovery; never invokes Provider or sends email."""
import sqlite3
import unittest
from unittest.mock import patch

import db
import lanjing_intake_trial_service as TRIAL
import provider_efficiency_guard as GUARD


class RetiredCopyPolicyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        GUARD.ensure_tables(self.conn)
        self.customer={"id":"CUS-GATE-SYN","name":"Fictional Compounds",
            "status":"待背调","excluded":1,"exclude_reason":TRIAL.INTAKE.HOLD,
            "domain":"fictional.example","source_primary":"Customer Intake"}
        self.contact={"id":"CON-GATE-SYN","name":"Test Buyer",
            "email":"buyer@fictional.example","verify_result":"通过",
            "email_mx":1,"verified_at":"2026-11-22","is_do_not_send":0}
        self.conn.execute(
            "INSERT INTO customers(id,name,source_primary,status,excluded,exclude_reason,domain) "
            "VALUES('CUS-GATE-SYN','Fictional Compounds','Customer Intake','待背调',1,?,'fictional.example')",
            (TRIAL.INTAKE.HOLD,))
        self.conn.execute(
            "INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,status,customer_id,created_at,updated_at) "
            "VALUES('INT-GATE-SYN','usr_alex','manual','gate-synthetic','created_hold','CUS-GATE-SYN','2026-11-22','2026-11-22')")
        self.conn.execute(
            "INSERT INTO crm_intake_trial_jobs(customer_id,stage,last_error,attempts,next_attempt_at,updated_at) "
            "VALUES('CUS-GATE-SYN','needs_human','copy_generation:provider_copy_rejected_cached:identical_source_rejected_by_central_gate',3,'2026-11-22','2026-11-22')")
        self.conn.execute(
            "INSERT INTO provider_copy_yield(customer_id,task_name,evidence_hash,guard_version,last_outcome,reason,rejected_count,attempt_count) "
            "VALUES('CUS-GATE-SYN','generate_initial_outreach_v1:central_copy_gate','old-digest','old-v2','provider_copy_rejected',?,3,3)",
            ('provider_hard_risk_flags',))
        self.conn.commit()

    def _proofs(self):
        return (patch.object(TRIAL,'_entry',return_value=self.customer),
                patch.object(TRIAL,'_candidate',return_value=self.contact),
                patch.object(TRIAL.PROGRESS,'project',
                    return_value={'stages':[{'done':True}]*3}),
                patch.object(TRIAL.FIRST,'_facts',
                    return_value=(self.customer,{'restrictions':[]})),
                patch.object(TRIAL,'_hard_errors',return_value=[]))

    def _exercise(self,apply):
        guards=self._proofs()
        for p in guards:p.start()
        try:return TRIAL.reconcile_retired_v3_copy_failures(
            self.conn,limit=2,apply=apply)
        finally:
            for p in reversed(guards):p.stop()

    def test_read_only_preview_and_bounded_idempotent_enqueue(self):
        before=self.conn.total_changes
        dry=self._exercise(False)
        self.assertEqual(dry['eligible'],1)
        self.assertEqual(dry['requeued'],0)
        self.assertEqual(self.conn.total_changes,before)
        changed=self._exercise(True)
        self.assertEqual(changed['requeued'],1)
        self.assertEqual(self.conn.execute(
            "SELECT stage FROM crm_intake_trial_jobs").fetchone()[0],"pending")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self._exercise(True)['requeued'],0)
        audit=self.conn.execute("SELECT count(*) FROM change_log WHERE field=?",
                (TRIAL.RETIRED_V3_RECOVERY_FIELD,)).fetchone()[0]
        self.assertEqual(audit,1)

    def test_genuine_unknown_grade_is_not_recovered(self):
        self.conn.execute("UPDATE provider_copy_yield SET reason=?",
                          ('unknown_product_not_in_lanjing_catalogue',))
        self.assertEqual(self._exercise(True)['requeued'],0)

    def test_non_verified_contact_or_explicit_suppression_is_not_recovered(self):
        with patch.object(TRIAL,'_entry',return_value=self.customer),\
             patch.object(TRIAL,'_candidate',return_value={**self.contact,'is_do_not_send':1}):
            self.assertEqual(TRIAL.reconcile_retired_v3_copy_failures(
                self.conn,apply=True)['requeued'],0)
        proof=self._proofs()
        for p in proof:p.start()
        try:
            with patch.object(TRIAL,'_hard_errors',return_value=['explicit_optout']):
                self.assertEqual(TRIAL.reconcile_retired_v3_copy_failures(
                    self.conn,apply=True)['requeued'],0)
        finally:
            for p in reversed(proof):p.stop()

