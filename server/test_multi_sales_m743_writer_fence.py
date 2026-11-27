"""M743 writer fence protocol rehearsal; temporary example.test only."""
from __future__ import annotations

import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from dataclasses import replace

import multi_sales_cooperative_writer_fence_m743 as M
from test_multi_sales_m742_shadow_worker import DualAccountShadowTests


class CooperativeWriterFenceTests(unittest.TestCase):
    def setUp(self):
        fx=DualAccountShadowTests(
            "test_requires_both_owner_bound_m740_verifications")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.proto=M.SyntheticWriterFence(fx.worker)
        self.epoch=1

    def ready(self):
        self.fx.config_pair()
        return self.stop_both()

    def stop_both(self):
        epoch=self.proto.request_quiesce(epoch=self.epoch)
        for spec in self.fx.specs:
            self.proto.writer_stopped_ack(spec.account_id,epoch=epoch)
        self.proto.activate_shadow(epoch=epoch)
        self.epoch=epoch
        return epoch

    def test_fake_fence_never_claims_live_4192_lock(self):
        state=self.proto.status()
        self.assertEqual(state["phase"],"legacy")
        self.assertEqual(state["epoch"],1)
        self.assertFalse(state["real_4192_cooperation_installed"])
        self.assertFalse(state["can_stop_4192"])
        self.assertFalse(state["can_send"])
        self.assertEqual(state["smtp_messages_sent"],0)
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.forbid_live_cutover()

    def test_two_independent_acks_needed_before_shadow(self):
        epoch=self.proto.request_quiesce(epoch=1)
        self.proto.writer_stopped_ack(self.fx.specs[0].account_id,epoch=epoch)
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.activate_shadow(epoch=epoch)
        self.proto.writer_stopped_ack(self.fx.specs[1].account_id,epoch=epoch)
        self.proto.activate_shadow(epoch=epoch)
        self.assertEqual(self.proto.status()["phase"],"shadow")
        self.assertFalse(self.proto.status()["can_send"])

    def test_pending_old_queue_prevents_ack_or_activation(self):
        old=self.fx.legacy[0]
        with sqlite3.connect(old) as q:
            q.execute("INSERT INTO outbox VALUES('EML-FICT-OLD','pending')")
        epoch=self.proto.request_quiesce(epoch=1)
        for spec in self.fx.specs:
            with self.assertRaisesRegex(M.WriterFenceRefused,"pending"):
                self.proto.writer_stopped_ack(spec.account_id,epoch=epoch)
        with sqlite3.connect(old) as q:
            q.execute("UPDATE outbox SET status='sent'")
        for spec in self.fx.specs:
            self.proto.writer_stopped_ack(spec.account_id,epoch=epoch)
        self.proto.activate_shadow(epoch=epoch)
        self.assertEqual(self.proto.status()["phase"],"shadow")

    def test_legacy_active_claim_persists_across_restart_and_blocks_switch(self):
        uid="EML-FICT-OLD-ACTIVE"
        self.proto.legacy_admit(uid,self.fx.specs[0].account_id,epoch=1)
        epoch=self.proto.request_quiesce(epoch=1)
        restarted=M.SyntheticWriterFence(self.fx.worker)
        self.assertEqual(restarted.status()["old_active"],1)
        with self.assertRaises(M.WriterFenceRefused):
            restarted.writer_stopped_ack(self.fx.specs[0].account_id,epoch=epoch)
        with sqlite3.connect(self.fx.legacy[0]) as q:
            q.execute("INSERT INTO outbox VALUES(?,'pending')",(uid,))
        with self.assertRaises(M.WriterFenceRefused):
            restarted.legacy_complete(uid,self.fx.specs[0].account_id)
        with sqlite3.connect(self.fx.legacy[0]) as q:
            q.execute("UPDATE outbox SET status='sent'")
        restarted.legacy_complete(uid,self.fx.specs[0].account_id)
        for spec in self.fx.specs:
            restarted.writer_stopped_ack(spec.account_id,epoch=epoch)
        restarted.activate_shadow(epoch=epoch)
        self.assertEqual(restarted.status()["old_active"],0)

    def test_stale_old_generation_never_enqueues_after_quiesce(self):
        epoch=self.proto.request_quiesce(epoch=1)
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.legacy_admit("EML-FICT-STALE",
                self.fx.specs[0].account_id,epoch=1)
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.legacy_admit("EML-FICT-NEW",
                self.fx.specs[0].account_id,epoch=epoch)
        self.assertEqual(self.proto.status()["old_active"],0)

    def test_shadow_job_needs_current_auth_and_frozen_policy(self):
        epoch=self.stop_both()
        job=self.fx.job(0)
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.reserve_new_shadow(job,epoch=epoch,
                now_beijing=self.fx.scheduled)
        self.assertEqual(self.proto.status()["unknown_new_claim_count"],0)
        self.fx.save_profile(0)
        self.fx.auth(0)
        self.proto.reserve_new_shadow(self.fx.job(0),epoch=epoch,
            now_beijing=self.fx.scheduled)
        self.assertEqual(self.proto.status()["unknown_new_claim_count"],1)

    def test_two_accounts_each_one_shot_no_smtp_and_no_retry(self):
        epoch=self.ready()
        for i in (0,1):
            job=self.fx.job(i)
            result=self.proto.reserve_new_shadow(
                job,epoch=epoch,now_beijing=self.fx.scheduled)
            self.assertTrue(result["gate_and_shadow_claims_recorded"])
            self.assertEqual(result["state"],"delivery_unknown")
            self.assertFalse(result["real_4192_cooperation_installed"])
            self.assertFalse(result["new_real_smtp_authorized"])
            self.assertFalse(result["can_send"])
            self.assertEqual(result["smtp_messages_sent"],0)
            with self.assertRaises(Exception):
                self.proto.reserve_new_shadow(
                    job,epoch=epoch,now_beijing=self.fx.scheduled)
        self.assertEqual(self.proto.status()["unknown_new_claim_count"],2)
        with sqlite3.connect(self.proto.path) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM m743_new_claims").fetchone()[0],2)
        self.assertNotIn("sendmail",[name for name,*rest in self.fx.events])

    def test_crash_after_gate_before_account_queue_stays_unknown(self):
        epoch=self.ready()
        job=self.fx.job(0)
        def crash():
            raise SystemExit("mock power loss after gate durable commit")
        with self.assertRaises(SystemExit):
            self.proto.reserve_new_shadow(
                job,epoch=epoch,now_beijing=self.fx.scheduled,
                after_gate_commit=crash)
        self.assertEqual(self.proto.status()["unknown_new_claim_count"],1)
        self.assertEqual(self.fx.worker.global_status(
            self.fx.fixture.fx.email_id(0))["state"],"no_claim")
        restarted=M.SyntheticWriterFence(self.fx.worker)
        with self.assertRaises(M.WriterFenceRefused):
            restarted.reserve_new_shadow(job,epoch=epoch,
                now_beijing=self.fx.scheduled)

    def test_fake_legacy_history_id_blocks_shadow_even_after_ack(self):
        epoch=self.ready()
        job=self.fx.job(0)
        with sqlite3.connect(self.fx.legacy[1]) as q:
            q.execute("INSERT INTO outbox VALUES(?,'sent')",
                      (self.fx.fixture.fx.email_id(0),))
        with self.assertRaises(Exception):
            self.proto.reserve_new_shadow(job,epoch=epoch,
                now_beijing=self.fx.scheduled)
        self.assertEqual(self.proto.status()["unknown_new_claim_count"],0)

    def test_expired_epoch_blocks_shadow_even_without_other_claim(self):
        epoch=self.ready()
        with self.assertRaisesRegex(M.WriterFenceRefused,"generation"):
            self.proto.reserve_new_shadow(self.fx.job(0),epoch=epoch-1,
                now_beijing=self.fx.scheduled)
        self.assertEqual(self.proto.status()["unknown_new_claim_count"],0)

    def test_rollback_from_quiesce_requires_both_resume_ack(self):
        stop=self.proto.request_quiesce(epoch=1)
        rollback=self.proto.request_rollback(epoch=stop)
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.complete_rollback(epoch=rollback)
        for spec in self.fx.specs:
            self.proto.old_writer_resume_ack(spec.account_id,epoch=rollback)
        legacy=self.proto.complete_rollback(epoch=rollback)
        self.assertEqual(legacy,rollback+1)
        self.proto.legacy_admit("EML-FICT-FRESH-OLD",
            self.fx.specs[0].account_id,epoch=legacy)
        self.assertEqual(self.proto.status()["old_active"],1)

    def test_rollback_from_empty_shadow_is_explicit_no_auto_restart(self):
        epoch=self.stop_both()
        rollback=self.proto.request_rollback(epoch=epoch)
        self.assertEqual(self.proto.status()["phase"],"rollback_hold")
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.legacy_admit("EML-FICT-SEND",
                self.fx.specs[0].account_id,epoch=rollback)
        for spec in self.fx.specs:
            self.proto.old_writer_resume_ack(spec.account_id,epoch=rollback)
        self.proto.complete_rollback(epoch=rollback)
        self.assertEqual(self.proto.status()["phase"],"legacy")

    def test_rollback_after_any_uncertain_new_claim_holds_both(self):
        epoch=self.ready()
        self.proto.reserve_new_shadow(self.fx.job(1),epoch=epoch,
            now_beijing=self.fx.scheduled)
        rollback=self.proto.request_rollback(epoch=epoch)
        for spec in self.fx.specs:
            self.proto.old_writer_resume_ack(spec.account_id,epoch=rollback)
        with self.assertRaisesRegex(M.WriterFenceRefused,"unknown delivery"):
            self.proto.complete_rollback(epoch=rollback)
        self.assertEqual(self.proto.status()["phase"],"rollback_hold")
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.legacy_admit("EML-FICT-OLD-RESUME",
                self.fx.specs[0].account_id,epoch=rollback)
        with self.assertRaises(Exception):
            self.proto.reserve_new_shadow(self.fx.job(0),epoch=rollback,
                now_beijing=self.fx.scheduled)

    def test_global_m742_attempt_outside_gate_prevents_rollback(self):
        epoch=self.stop_both()
        self.fx.save_profile(0)
        self.fx.auth(0)
        self.fx.worker.simulate_one_shot(
            self.fx.job(0),now_beijing=self.fx.scheduled)
        rollback=self.proto.request_rollback(epoch=epoch)
        for spec in self.fx.specs:
            self.proto.old_writer_resume_ack(spec.account_id,epoch=rollback)
        with self.assertRaisesRegex(M.WriterFenceRefused,"M742 global"):
            self.proto.complete_rollback(epoch=rollback)

    def test_wrong_owner_and_duplicate_fake_legacy_claim_rejected(self):
        uid="EML-FICT-DUP-OLD"
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.legacy_admit(uid,"mail_other",epoch=1)
        self.proto.legacy_admit(uid,self.fx.specs[0].account_id,epoch=1)
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.legacy_admit(uid,self.fx.specs[1].account_id,epoch=1)

    def test_concurrent_legacy_claim_and_quiesce_are_serialized(self):
        uid="EML-FICT-RACE-OLD"
        def admit():
            try:
                self.proto.legacy_admit(
                    uid,self.fx.specs[0].account_id,epoch=1)
                return True
            except M.WriterFenceRefused:
                return False
        def quiesce():
            return self.proto.request_quiesce(epoch=1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(admit)
            b=pool.submit(quiesce)
            old_admitted=a.result()
            epoch=b.result()
        self.assertEqual(epoch,2)
        self.assertEqual(self.proto.status()["phase"],"quiescing")
        if old_admitted:
            self.assertEqual(self.proto.status()["old_active"],1)
            with self.assertRaises(M.WriterFenceRefused):
                self.proto.writer_stopped_ack(
                    self.fx.specs[0].account_id,epoch=epoch)
        else:
            self.assertEqual(self.proto.status()["old_active"],0)
        with self.assertRaises(M.WriterFenceRefused):
            self.proto.legacy_admit(
                "EML-FICT-POST-QUIESCE",
                self.fx.specs[1].account_id,epoch=1)

    def test_non_test_env_does_not_construct_gate(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(M.WriterFenceRefused):
                M.SyntheticWriterFence(self.fx.worker)


if __name__=="__main__":
    unittest.main()
