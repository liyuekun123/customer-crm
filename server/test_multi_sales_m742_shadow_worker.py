"""M742 two-account shadow worker integration: fake example.test only.

No genuine SMTP/IMAP, real credentials, production SQLite or live dispatch.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import multi_sales_dual_smtp_shadow_worker_m742 as M
import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_smtp_auth_only_m738 as AUTH
import multi_sales_smtp_settings_m736 as SETTINGS
import multi_sales_smtp_auth_receipt_m740 as RECEIPT
from test_multi_sales_m738_smtp_auth_only import FakeSMTP
from test_multi_sales_m729_dispatch_gate import FinalDispatchSnapshotTests


class DualAccountShadowTests(unittest.TestCase):
    def setUp(self):
        fixture=FinalDispatchSnapshotTests(
            "test_at_exact_scheduled_minute_proof_passes_but_no_smtp")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.crm=fixture.g.db
        self.specs=(fixture.fx.spec(0),fixture.fx.spec(1))
        self.root=self.specs[0].control_path.parent.parent.parent
        self.assertEqual(self.root,self.specs[1].control_path.parent.parent.parent)
        self.scheduled=fixture.scheduled
        self.events=[]
        self.keydir=self.crm.parent/"m742_fake_master_key"
        vault=patch.object(SETTINGS.VAULT,"key_directory",
                           return_value=self.keydir)
        vault.start();self.addCleanup(vault.stop)
        def fake_resolve(db,root,actor,account):
            found=[spec for spec in self.specs if
                   spec.owner_user_id==actor and spec.account_id==account
                   and Path(db).resolve()==self.crm.resolve()
                   and Path(root).resolve()==self.root.resolve()]
            if len(found)!=1:
                raise SETTINGS.SMTPSettingsRefused("Wrong fictional owner")
            return found[0]
        owner=patch.object(SETTINGS,"resolve_owner_spec",
                           side_effect=fake_resolve)
        owner.start();self.addCleanup(owner.stop)
        with AUTH._guard:
            AUTH._attempts.clear()
            AUTH._active.clear()
        self.legacy=[]
        for i in range(2):
            path=self.crm.parent/f"m742_old_legacy_{i}.db"
            with sqlite3.connect(path) as conn:
                conn.execute("CREATE TABLE outbox(external_id TEXT,status TEXT)")
            os.chmod(path,0o600)
            self.legacy.append(path)
        self.worker=M.DualShadowWorker(
            self.crm,self.root,self.specs,tuple(self.legacy))

    def save_profile(self,i):
        spec=self.specs[i]
        current=SETTINGS._load(self.root,spec)
        revision=SETTINGS._revision(current)
        mode="replace" if current else "create"
        payload={
            "smtp_host":"smtp.hostinger.com","smtp_port":465,
            "security":"ssl_tls","smtp_login":spec.sender,
            "password":"FAKE-ONLY-APPLICATION-SECRET-"+str(i),
            "credential_mode":mode,"expected_revision":revision}
        return SETTINGS.save(self.crm,self.root,
            spec.owner_user_id,spec.account_id,payload)

    def auth(self,i):
        spec=self.specs[i]
        resolver=lambda host,port,*,type:[
            (socket.AF_INET,socket.SOCK_STREAM,6,"",
             ("93.184.215.14",port))]
        factory=lambda mode,ip,host,port,ctx:FakeSMTP(
            mode,ip,host,port,ctx,self.events)
        return AUTH.verify_for_owner(
            self.crm,self.root,spec.owner_user_id,spec.account_id,
            resolver=resolver,factory=factory,now=1000)

    def config_pair(self):
        for i in range(2):
            self.save_profile(i)
            self.auth(i)

    def job(self,i):
        claim,mime=self.fixture.prepare(i)
        spec=self.specs[i]
        data=SETTINGS._load(self.root,spec)
        return M.ShadowJob(
            spec.account_id,spec.owner_user_id,
            SETTINGS._revision(data),
            claim,mime,spec.sender,(f"buyer{i}@example.test",))

    def test_requires_both_owner_bound_m740_verifications(self):
        job=self.job(0)
        with self.assertRaisesRegex(M.ShadowWorkerRefused,"AUTH revision"):
            self.worker.preflight(job,now_beijing=self.scheduled)
        self.save_profile(0)
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.preflight(self.job(0),now_beijing=self.scheduled)
        self.auth(0)
        proof=self.worker.preflight(self.job(0),
                                   now_beijing=self.scheduled)
        self.assertFalse(proof["can_send"])
        self.assertFalse(proof["legacy_4192_writer_exclusion_acquired"])
        self.assertFalse(proof["cross_database_send_atomic"])
        self.assertEqual(proof["smtp_messages_sent"],0)
        self.assertNotIn("buyer0@example.test",str(proof))

    def test_both_accounts_independent_shadow_cas_without_real_smtp(self):
        self.config_pair()
        for i in range(2):
            job=self.job(i)
            proof=self.worker.preflight(job,now_beijing=self.scheduled)
            self.assertTrue(proof["credential_revision_current"])
            outcome=self.worker.simulate_one_shot(
                job,now_beijing=self.scheduled)
            self.assertTrue(outcome["global_unique_claim_committed"])
            self.assertTrue(outcome["private_queue_cas_committed"])
            self.assertEqual(outcome["simulated_state"],"delivery_unknown")
            self.assertFalse(outcome["retry_allowed"])
            self.assertFalse(outcome["can_send"])
            self.assertEqual(outcome["smtp_messages_sent"],0)
            self.assertEqual(self.worker.global_status(
                self.fixture.fx.email_id(i))["state"],"delivery_unknown")
            with self.assertRaises(M.ShadowWorkerRefused):
                self.worker.simulate_one_shot(
                    job,now_beijing=self.scheduled)
        with sqlite3.connect(self.worker.global_ledger) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM m742_global_claims").fetchone()[0],2)
        self.assertNotIn("sendmail",[e[0] for e in self.events])
        self.assertEqual([e[0] for e in self.events].count("login"),2)

    def test_credential_rotation_revokes_only_its_own_preflight(self):
        self.config_pair()
        job0=self.job(0)
        job1=self.job(1)
        self.assertTrue(self.worker.preflight(job0,
                        now_beijing=self.scheduled)["ok"])
        self.save_profile(0)
        self.assertFalse(RECEIPT.status(
            self.crm,self.root,*(
                self.specs[0].owner_user_id,self.specs[0].account_id)
            )["smtp_auth_proof_current"])
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.preflight(job0,now_beijing=self.scheduled)
        self.assertTrue(self.worker.preflight(job1,
                        now_beijing=self.scheduled)["ok"])
        self.auth(0)
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.preflight(job0,now_beijing=self.scheduled)
        self.assertTrue(self.worker.preflight(
            self.job(0),now_beijing=self.scheduled)["ok"])

    def test_legacy_already_queued_or_sent_id_blocks_global_attempt(self):
        self.config_pair()
        job=self.job(0)
        for state in ("pending","sent","delivery_unknown"):
            with self.subTest(state=state):
                with sqlite3.connect(self.legacy[0]) as c:
                    c.execute("DELETE FROM outbox")
                    c.execute("INSERT INTO outbox VALUES(?,?)",
                              (self.fixture.fx.email_id(0),state))
                with self.assertRaisesRegex(
                        M.ShadowWorkerRefused,"Legacy queue already owns"):
                    self.worker.simulate_one_shot(
                        job,now_beijing=self.scheduled)
                self.assertEqual(self.worker.global_status(
                    self.fixture.fx.email_id(0))["state"],"no_claim")

    def test_after_global_commit_crash_never_retries_even_without_private_cas(self):
        self.config_pair()
        job=self.job(1)
        def crash():
            raise SystemExit("fictional crash after global fsynced claim")
        with self.assertRaises(SystemExit):
            self.worker.simulate_one_shot(
                job,now_beijing=self.scheduled,
                after_global_commit=crash)
        eid=self.fixture.fx.email_id(1)
        self.assertEqual(self.worker.global_status(eid)["state"],
                         "delivery_unknown")
        self.assertEqual(BOUNDARY.status_readonly(
            self.specs[1],eid)["state"],"no_attempt_recorded")
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.simulate_one_shot(
                job,now_beijing=self.scheduled)

    def test_after_private_commit_crash_stays_unknown_in_both_ledgers(self):
        self.config_pair()
        job=self.job(0)
        def crash():
            raise SystemExit("fictional post queue CAS crash")
        with self.assertRaises(SystemExit):
            self.worker.simulate_one_shot(
                job,now_beijing=self.scheduled,
                after_private_commit=crash)
        eid=self.fixture.fx.email_id(0)
        self.assertEqual(self.worker.global_status(eid)["state"],
                         "delivery_unknown")
        self.assertEqual(BOUNDARY.status_readonly(
            self.specs[0],eid)["state"],"delivery_unknown")
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.simulate_one_shot(
                job,now_beijing=self.scheduled)

    def test_mutated_mime_sender_and_approval_block_before_global_claim(self):
        self.config_pair()
        job=self.job(0)
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.simulate_one_shot(
                replace(job,envelope_from=self.specs[1].sender),
                now_beijing=self.scheduled)
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.simulate_one_shot(
                replace(job,encoded_mime="not base64"),
                now_beijing=self.scheduled)
        self.fixture.g.conn.execute(
            "UPDATE email_outbox SET approval_status='revoked' WHERE id=?",
            (self.fixture.fx.email_id(0),))
        self.fixture.g.conn.commit()
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.simulate_one_shot(job,now_beijing=self.scheduled)
        self.assertFalse(self.worker.global_ledger.exists())

    def test_wrong_local_hours_and_not_due_refuse_without_claim(self):
        self.config_pair()
        job=self.job(0)
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.simulate_one_shot(
                job,now_beijing=self.scheduled.replace(hour=8))
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.simulate_one_shot(
                job,now_beijing=self.scheduled.replace(hour=23))
        self.assertFalse(self.worker.global_ledger.exists())

    def test_duplicate_global_claim_cross_account_email_id_refused(self):
        self.config_pair()
        job=self.job(0)
        self.worker.simulate_one_shot(job,now_beijing=self.scheduled)
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker._global_reserve(
                self.fixture.fx.email_id(0),self.specs[1],
                SETTINGS._revision(SETTINGS._load(self.root,self.specs[1])))
        with sqlite3.connect(self.worker.global_ledger) as c:
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM m742_global_claims").fetchone()[0],1)

    def test_real_sender_and_non_temp_runtime_cannot_run_even_with_test_flag(self):
        real_spec=replace(self.specs[0],sender="alex@lanjingchemical.com")
        with self.assertRaises(Exception):
            M.DualShadowWorker(self.crm,self.root,
                               (real_spec,self.specs[1]),tuple(self.legacy))
        with self.assertRaises(M.ShadowWorkerRefused):
            M.DualShadowWorker(Path("/Users/nonexistent/crm.db"),
                self.root,self.specs,tuple(self.legacy))
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.reject_production_dispatch()

    def test_forged_thread_and_unsanctioned_attachment_fail_no_global_claim(self):
        self.config_pair()
        job=self.job(0)
        for change in ("thread","extra_attachment"):
            with self.subTest(change=change):
                msg,_=self.fixture.k.msg(0)
                if change=="thread":
                    msg["In-Reply-To"]="<unapproved@example.test>"
                else:
                    msg.add_attachment(
                        b"FAKE-UNAPPROVED",maintype="application",
                        subtype="pdf",filename="not-approved.pdf")
                claim,mime=self.fixture.fx.fake_payload(0,message=msg)
                fake=replace(job,assertion=claim,encoded_mime=mime)
                with self.assertRaises(M.ShadowWorkerRefused):
                    self.worker.simulate_one_shot(
                        fake,now_beijing=self.scheduled)
                self.assertFalse(self.worker.global_ledger.exists())

    def test_concurrent_two_workers_global_claim_exactly_once(self):
        self.config_pair()
        job=self.job(0)
        self.assertTrue(self.worker.preflight(
            job,now_beijing=self.scheduled)["ok"])
        email_id=self.fixture.fx.email_id(0)
        revision=job.profile_revision
        def race(i):
            try:
                self.worker._global_reserve(email_id,self.specs[i],revision)
                return True
            except M.ShadowWorkerRefused:
                return False
        with ThreadPoolExecutor(max_workers=2) as executor:
            results=list(executor.map(race,(0,1)))
        self.assertEqual(results.count(True),1)
        self.assertEqual(results.count(False),1)
        with sqlite3.connect(self.worker.global_ledger) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM m742_global_claims").fetchone()[0],1)
        with self.assertRaises(M.ShadowWorkerRefused):
            self.worker.simulate_one_shot(job,now_beijing=self.scheduled)

    def test_no_fake_mode_denies_even_fictional_account(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(M.ShadowWorkerRefused):
                M.DualShadowWorker(self.crm,self.root,
                    self.specs,tuple(self.legacy))


if __name__=="__main__":
    unittest.main()
