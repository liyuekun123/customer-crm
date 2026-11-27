"""M725 two real OS processes, immutable formal handoff and deny real SMTP.

All actors in this suite are fictional, DBs live under a disposable temp
folder, no credentials/IMAP/SMTP or live mail processing.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from test_multi_sales_m723_outbound_readiness import OutboundReadinessTests
from scripts.m725_verify_real_account_audit_workers import _call,_line


WORKER=Path(__file__).resolve().parent/"multi_sales_mail_hub_worker_m725.py"
ACTORS=(
    ("mail_alex_lanjing","usr_alex","alex@example.test",4192),
    ("mail_iris","usr_iris","iris@example.test",4193),
)


class IsolatedAccountAuditWorkerTests(unittest.TestCase):
    def setUp(self):
        fixture=OutboundReadinessTests(
            "test_4193_exposes_owner_scoped_zero_mail_actions_only")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.db=fixture.db
        self.conn=fixture.conn
        self.root=fixture.folders
        self.queue_paths=(fixture.alex,fixture.iris)
        self.children=[]
        self.addCleanup(self._stop_children)
        # The small existing M723 fixture initializes the customer schema
        # but not the later personal-handoff migration. Reproduce only that
        # formal schema in disposable SQLite; never run a production DDL.
        self.conn.execute("""CREATE TABLE IF NOT EXISTS
            personal_email_handoff_intents(
            email_id TEXT PRIMARY KEY,
            sales_owner_user_id TEXT NOT NULL,
            mailbox_account_id TEXT NOT NULL,
            approved_content_hash TEXT NOT NULL,
            send_at_beijing TEXT NOT NULL,
            state TEXT NOT NULL,remote_msgid TEXT,
            created_at TEXT NOT NULL,changed_at TEXT NOT NULL)""")
        for aid,uid,sender,_ in ACTORS:
            self.conn.execute(
                "UPDATE channel_accounts SET address_normalized=? WHERE id=?",
                (sender,aid))
        self.conn.commit()

    def _stop_children(self):
        for child in self.children:
            if child.poll() is None:
                child.stdin.close()
                try:child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill();child.wait(timeout=3)
            for pipe in (child.stdout,child.stderr):
                pipe.close()

    def start(self,index,*,override=None,env_add=None):
        aid,uid,sender,port=ACTORS[index]
        args=[sys.executable,"-B",str(WORKER),
              "--account-id",aid,"--synthetic",
              "--database",str(self.db),
              "--runtime",str(self.root),
              "--queue",str(self.queue_paths[index]),
              "--actor",uid,"--sender",sender,
              "--port",str(port)]
        if override is not None:args=override
        banned=("MAIL_PASS","MAIL_USER","QUEUE_DB","SMTP_HOST","IMAP_HOST",
                "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED",
                "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED",
                "LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED")
        env={k:v for k,v in os.environ.items()
             if k not in banned
             and not k.upper().startswith(("MAIL_","SMTP_","IMAP_"))}
        env["CRM_TEST_MODE"]="1"
        env["PYTHONDONTWRITEBYTECODE"]="1"
        env.update(env_add or {})
        proc=subprocess.Popen(args,stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                              text=True,bufsize=1,env=env)
        self.children.append(proc)
        return proc,_line(proc)

    @staticmethod
    def command(child,index,op,**kwargs):
        return _call(child,{"op":op,"account_id":ACTORS[index][0],**kwargs})

    def _approved_handoff(self,aid="mail_alex_lanjing",uid="usr_alex",
                           email_id="EML-FICT-APPROVED"):
        self.conn.execute(
            """INSERT INTO customers(id,name,owner_user_id)
               VALUES('CUS-M725','Fictional Mock Customer',?)""",(uid,))
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,status,approval_status,content_hash,
               approved_content_hash,approved_by,approved_at,
               mailbox_account_id,sales_owner_user_id,send_at_beijing,to_addr)
               VALUES(?, 'CUS-M725', 'approved','approved',?,?,
                      'usr_fake_approver','2026-11-04 12:00:00',?,?,?,
                      'example.buyer@example.test')""",
            (email_id,"a"*64,"a"*64,
             aid,uid,"2026-11-07T09:00:00"))
        self.conn.execute(
            """INSERT INTO personal_email_handoff_intents(
               email_id,sales_owner_user_id,mailbox_account_id,
               approved_content_hash,send_at_beijing,state,remote_msgid,
               created_at,changed_at)
               VALUES(?,?,?,?,?,'in_flight',NULL,?,?)""",
            (email_id,uid,aid,"a"*64,"2026-11-07T09:00:00",
             "2026-11-04 12:00:00","2026-11-04 12:00:00"))
        self.conn.commit()

    def test_two_real_processes_never_share_queue_or_identity(self):
        self.fixture.add_physical(
            self.queue_paths[0],
            [("EML-FICT-HISTORY","sent","sent","archived")])
        a,a_ready=self.start(0)
        b,b_ready=self.start(1)
        self.assertTrue(a_ready["ok"])
        self.assertTrue(b_ready["ok"])
        self.assertNotEqual(a_ready["pid"],b_ready["pid"])
        self.assertNotEqual(a_ready["account_id"],b_ready["account_id"])
        r0=self.command(a,0,"snapshot")
        r1=self.command(b,1,"snapshot")
        self.assertEqual((r0["physical_queue_jobs"],r1["physical_queue_jobs"]),
                         (1,0))
        self.assertEqual((r0["physical_port"],r1["physical_port"]),(4192,4193))
        self.assertFalse(r0["can_send"])
        self.assertFalse(r1["can_send"])
        self.assertEqual(self.command(a,0,"ping")["pid"],a.pid)
        self.assertEqual(self.command(b,1,"ping")["pid"],b.pid)
        self.assertEqual(self.command(a,0,"stop")["stopping"],True)
        self.assertEqual(self.command(b,1,"stop")["stopping"],True)

    def test_mutating_send_enqueue_cancel_or_retry_commands_all_denied(self):
        c,_=self.start(0)
        for op in ("send","enqueue","approve","cancel","retry","scan_imap",
                   "read_secret","claim_due"):
            with self.subTest(op=op):
                result=self.command(c,0,op)
                self.assertFalse(result["ok"])
                self.assertFalse(result["can_send"])
        self.assertTrue(self.command(c,0,"ping")["ok"])

    def test_cross_account_command_never_switches_worker_identity(self):
        c,_=self.start(0)
        result=self.command(c,1,"snapshot")
        self.assertFalse(result["ok"])
        self.assertEqual(self.command(c,0,"ping")["account_id"],
                         "mail_alex_lanjing")

    def test_real_formal_approval_still_requires_extra_physical_gates(self):
        self._approved_handoff()
        c,_=self.start(0)
        valid=self.command(c,0,"approval_probe",
                           email_id="EML-FICT-APPROVED")
        self.assertTrue(valid["formal_immutable_approval_intent_consistent"])
        self.assertFalse(valid["physical_queue_already_has_job"])
        self.assertTrue(valid["requires_physical_mime_and_current_policy"])
        self.assertTrue(valid["requires_atomic_submission_guard"])
        self.assertFalse(valid["can_send"])
        self.assertFalse(valid["safe_to_auto_retry"])
        self.assertNotIn("example.buyer@example.test",str(valid))

    def test_cancelled_formal_approval_stops_worker_on_next_command(self):
        self._approved_handoff()
        c,_=self.start(0)
        before=self.command(c,0,"approval_probe",
                            email_id="EML-FICT-APPROVED")
        self.assertTrue(before["formal_immutable_approval_intent_consistent"])
        self.conn.execute(
            """UPDATE email_outbox SET approval_status='revoked'
               WHERE id='EML-FICT-APPROVED'""")
        self.conn.commit()
        after=self.command(c,0,"approval_probe",
                           email_id="EML-FICT-APPROVED")
        self.assertFalse(after["formal_immutable_approval_intent_consistent"])
        self.assertFalse(after["can_send"])

    def test_approval_hash_must_be_real_sha256_shape_not_placeholder(self):
        self._approved_handoff()
        self.conn.execute(
            """UPDATE email_outbox SET content_hash='abc123',
                        approved_content_hash='abc123'
               WHERE id='EML-FICT-APPROVED'""")
        self.conn.execute(
            """UPDATE personal_email_handoff_intents
               SET approved_content_hash='abc123'
               WHERE email_id='EML-FICT-APPROVED'""")
        self.conn.commit()
        child,_=self.start(0)
        proof=self.command(child,0,"approval_probe",
                           email_id="EML-FICT-APPROVED")
        self.assertFalse(proof["formal_immutable_approval_intent_consistent"])
        self.assertTrue(proof["requires_independent_human_approval_attestation"])
        self.assertFalse(proof["can_send"])

    def test_old_physical_job_presence_blocks_any_safe_replay_claim(self):
        self._approved_handoff()
        self.fixture.add_physical(
            self.queue_paths[0],
            [("EML-FICT-APPROVED","delivery_unknown",None,None)])
        c,_=self.start(0)
        result=self.command(c,0,"approval_probe",
                            email_id="EML-FICT-APPROVED")
        self.assertTrue(result["formal_immutable_approval_intent_consistent"])
        self.assertTrue(result["physical_queue_already_has_job"])
        self.assertFalse(result["safe_to_auto_retry"])
        self.assertFalse(result["can_send"])

    def test_cross_mailbox_approved_message_not_an_iris_submission_grant(self):
        self._approved_handoff()
        c,_=self.start(1)
        result=self.command(c,1,"approval_probe",
                            email_id="EML-FICT-APPROVED")
        self.assertFalse(result["formal_immutable_approval_intent_consistent"])
        self.assertFalse(result["can_send"])

    def test_revoked_owner_cannot_keep_running_existing_process(self):
        c,_=self.start(1)
        self.assertTrue(self.command(c,1,"ping")["ok"])
        self.conn.execute(
            "UPDATE crm_users SET status='suspended' WHERE id='usr_iris'")
        self.conn.commit()
        denied=self.command(c,1,"snapshot")
        self.assertFalse(denied["ok"])
        self.assertFalse(denied["can_send"])

    def test_process_restart_not_an_smtp_retry_and_no_sqlite_mutation(self):
        c,_=self.start(0)
        first=self.command(c,0,"snapshot")
        self.command(c,0,"stop")
        c.wait(timeout=3)
        before={x:x.stat().st_mtime_ns for x in
                (self.db,*self.queue_paths)}
        new,ready=self.start(0)
        self.assertNotEqual(c.pid,new.pid)
        self.assertEqual(first,self.command(new,0,"snapshot"))
        self.assertEqual(before,{x:x.stat().st_mtime_ns for x in
                                 (self.db,*self.queue_paths)})
        self.assertFalse(ready["smtp_enabled"])

    def test_synthetic_mode_refuses_nonfictional_sender(self):
        aid,uid,_,port=ACTORS[0]
        args=[sys.executable,"-B",str(WORKER),
              "--account-id",aid,"--synthetic",
              "--database",str(self.db),
              "--runtime",str(self.root),
              "--queue",str(self.queue_paths[0]),
              "--actor",uid,"--sender","alex@lanjingchemical.com",
              "--port",str(port)]
        proc,started=self.start(0,override=args)
        self.assertFalse(started["ok"])
        self.assertEqual(started["status"],"startup_refused")
        self.assertEqual(proc.wait(timeout=3),2)

    def test_worker_refuses_inherited_real_mail_user_or_secret(self):
        proc,started=self.start(0,env_add={"MAIL_USER":"alex@private.test"})
        self.assertFalse(started["ok"])
        self.assertEqual(proc.wait(timeout=3),2)

    def test_production_mode_forbids_custom_queue_and_crm_paths(self):
        args=[sys.executable,"-B",str(WORKER),
              "--account-id","mail_alex_lanjing",
              "--database",str(self.db),"--queue",str(self.queue_paths[0])]
        child,reply=self.start(0,override=args)
        self.assertFalse(reply["ok"])
        self.assertEqual(child.wait(timeout=3),2)


if __name__=="__main__":
    unittest.main()
