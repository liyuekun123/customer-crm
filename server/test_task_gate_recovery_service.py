import os
import tempfile
import unittest

import db
import agent_work_service as AWS
import task_gate_service as TGS
import task_gate_recovery_service as R


class GateRecoveryExecutorTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="gate-recovery-exec-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,domain,country,tz,status,created_at,updated_at
               ) VALUES(
                 'CUS-R1','Recovery Test','recovery.example','India','Asia/Kolkata',
                 '跟进中',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,country,target_country,country_validation_status,
                 country_validation_reason,website,domain,discovery_status,total_score,
                 crm_customer_id,created_at,updated_at
               ) VALUES(
                 'PRO-R1','Recovery Test','India','India','confirmed',
                 'official evidence','https://recovery.example','recovery.example',
                 'promoted_to_crm',70,'CUS-R1',?,?
               )""",
            (now, now),
        )
        self.conn.commit()
        self.orig_ai = AWS.IOAI.generate
        self.orig_check = AWS.EC.check
        self.orig_wa_queue = R.PWL.queue_contact

    def tearDown(self):
        AWS.IOAI.generate = self.orig_ai
        AWS.EC.check = self.orig_check
        R.PWL.queue_contact = self.orig_wa_queue
        self.conn.close()
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def fake_ai(self, conn, candidate_id, customer, contact, channel, gateway):
        payload = {
            "ok": True,
            "provider": {
                "mode": "fake",
                "effective_model": "test-model",
                "initial_outreach_prompt_version": "test-v1",
            },
            "context_hash": "ctx-test",
            "metadata": {"summary": "safe recovery draft"},
        }
        if channel == "email":
            payload.update({
                "subject": "Polymer additives inquiry",
                "body": "Dear Team,\n\nThis is Alex Li from Qingdao Luoke Chemical.",
            })
        else:
            payload["message"] = (
                "Hello, this is Alex Li from Qingdao Luoke Chemical. "
                "May I confirm who handles polymer additives sourcing?"
            )
        return payload

    def add_gate(self, gate_type, reason=None):
        task_id = AWS._ensure_human_gate_task(
            self.conn,
            "CUS-R1",
            "PRO-R1",
            reason or gate_type,
            gate_type=gate_type,
            evidence={"prospect_state": "recommended"},
        )
        self.conn.commit()
        return task_id

    def add_verified_email(self, cid="CON-R1", email="buyer@recovery.example"):
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,email_type,
                 email_status,is_primary,is_fallback,is_do_not_send,source,
                 verified_at,email_mx,verify_result,verify_note,notes
               ) VALUES(
                 ?,'CUS-R1','Buyer','Procurement Manager','采购',?,'named',
                 NULL,1,0,0,'manual verified',?,1,'通过','MX ok','verified'
               )""",
            (cid, email, db.now_str()),
        )
        self.conn.commit()

    def test_verified_email_recovers_gate_and_creates_only_awaiting_approval(self):
        task_id = self.add_gate(
            "no_valid_email",
            "所有已确认联系人都没有通过 MX 的邮箱，也没有已确认 WhatsApp",
        )
        self.add_verified_email()
        AWS.IOAI.generate = self.fake_ai

        out = R.execute_one(task_id)
        self.assertEqual(out["status"], "recovered")
        self.assertEqual(out["draft"]["channel"], "email")
        self.assertFalse(out["approved"])
        self.assertFalse(out["scheduled"])
        self.assertFalse(out["sent"])

        gate = self.conn.execute(
            "SELECT * FROM task_gates WHERE task_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        self.assertEqual(gate["status"], "resolved")
        human = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        self.assertEqual(human["status"], "done")

        outbox = self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",
            (out["draft"]["outbox_id"],),
        ).fetchone()
        self.assertEqual(outbox["status"], "awaiting_approval")
        self.assertEqual(outbox["approval_status"], "awaiting_approval")
        self.assertIsNone(outbox["approved_at"])
        self.assertIsNone(outbox["scheduled_at"])
        self.assertIsNone(outbox["sent_at"])
        first_count = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0]

        again = R.execute_one(task_id)
        self.assertEqual(again["status"], "no_open_gate")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            first_count,
        )

    def test_quota_wait_preserves_open_gate_and_verified_contact(self):
        task_id=self.add_gate("no_valid_email")
        self.add_verified_email()
        AWS.IOAI.generate=lambda *a,**kw:{"ok":False,"failure_kind":"provider_quota_wait","blocked":"provider_quota_wait","provider_attempts":0}
        before=dict(TGS.current_gate(self.conn,task_id))
        out=R.execute_one(task_id)
        self.assertEqual(out["status"],"provider_quota_wait")
        after=dict(TGS.current_gate(self.conn,task_id))
        for key in ("status","attempt_count","next_check_at"):
            self.assertEqual(after[key],before[key])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        AWS.IOAI.generate=self.fake_ai
        self.assertEqual(R.execute_one(task_id)["status"],"recovered")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'").fetchone()[0],1)

    def test_approval_cap_defers_gate_without_attempt_or_provider_call(self):
        task_id = self.add_gate(
            "no_valid_email",
            "所有已确认联系人都没有通过 MX 的邮箱，也没有已确认 WhatsApp",
        )
        self.add_verified_email()
        now = db.now_str()
        for i in range(10):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,
                     approval_status,content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"EML-CAP-{i:02d}", "CUS-R1", f"cap{i}@example.com",
                    "Cap", "Cap body", f"cap-hash-{i}", now, now,
                ),
            )
        self.conn.commit()

        calls = {"provider": 0}
        def forbidden_provider(*args, **kwargs):
            calls["provider"] += 1
            raise AssertionError("Provider must not run when approval cap is full")
        AWS.IOAI.generate = forbidden_provider

        before = TGS.current_gate(self.conn, task_id)
        self.assertEqual(before["attempt_count"], 0)
        out = R.execute_one(task_id)
        self.assertEqual(out["status"], "approval_cap_reached")
        self.assertFalse(out["attempt_advanced"])
        self.assertEqual(calls["provider"], 0)

        gate = TGS.current_gate(self.conn, task_id)
        self.assertEqual(gate["status"], "open")
        self.assertEqual(gate["attempt_count"], 0)
        self.assertEqual(gate["last_result"], "approval_cap_reached")
        self.assertIsNotNone(gate["next_check_at"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],
            10,
        )

    def test_no_timezone_recovers_only_after_real_timezone_is_available(self):
        self.conn.execute(
            "UPDATE customers SET tz=NULL,country=NULL WHERE id='CUS-R1'"
        )
        self.conn.execute(
            """UPDATE prospect_candidates
               SET country=NULL,target_country=NULL,country_validation_status='unknown'
               WHERE id='PRO-R1'"""
        )
        self.conn.commit()
        task_id = self.add_gate("no_timezone", "缺少客户时区")
        self.add_verified_email()
        AWS.IOAI.generate = self.fake_ai

        # The Gate must remain blocked while there is no resolvable timezone.
        first = R.execute_one(task_id)
        self.assertEqual(first["status"], "still_blocked")
        self.assertEqual(TGS.current_gate(self.conn, task_id)["attempt_count"], 1)

        # Simulate a later authoritative/manual timezone update and make the
        # Gate due again; P4.4 may then continue to the approval-gated draft.
        self.conn.execute(
            "UPDATE customers SET tz='Asia/Kolkata' WHERE id='CUS-R1'"
        )
        self.conn.execute(
            """UPDATE task_gates
               SET next_check_at='2000-01-01 00:00:00'
               WHERE task_id=? AND status='open'""",
            (task_id,),
        )
        self.conn.commit()
        second = R.execute_one(task_id)
        self.assertEqual(second["status"], "recovered")
        self.assertEqual(second["draft"]["channel"], "email")
        self.assertEqual(
            self.conn.execute(
                "SELECT approval_status FROM email_outbox WHERE id=?",
                (second["draft"]["outbox_id"],),
            ).fetchone()["approval_status"],
            "awaiting_approval",
        )

    def test_official_research_candidate_remains_blocked_when_mx_not_verified(self):
        task_id = self.add_gate("no_contact", "入 CRM 后没有可用联系人")
        AWS.EC.check = lambda email, check_mx=True: {
            "result": "检查失败",
            "mx_status": "error",
            "note": "temporary dns error",
        }

        def research(_website, _products):
            return {
                "website": "https://recovery.example",
                "contact_research_status": "contact_found",
                "errors": [],
                "contacts": [{
                    "name": "New Buyer",
                    "job_title": "Procurement Manager",
                    "email": "newbuyer@recovery.example",
                    "phone": None,
                    "whatsapp": None,
                    "source_type": "company_contact_page",
                    "source_url": "https://recovery.example/contact",
                    "source_text": "Procurement Manager newbuyer@recovery.example",
                    "verification_status": "likely",
                    "confidence": 0.8,
                    "role_reason": "procurement",
                }],
            }

        out = R.execute_one(task_id, research_fn=research)
        self.assertEqual(out["status"], "still_blocked")
        contact = self.conn.execute(
            "SELECT * FROM contacts WHERE email='newbuyer@recovery.example'"
        ).fetchone()
        self.assertIsNotNone(contact)
        # Transient DNS failure is not permanent DNC. The positive MX /
        # verified result gate must nevertheless block every automatic draft.
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertIsNone(contact["email_mx"])
        self.assertEqual(contact["verify_result"], "检查失败")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )
        gate = TGS.current_gate(self.conn, task_id)
        self.assertEqual(gate["attempt_count"], 1)
        self.assertIsNotNone(gate["next_check_at"])
        self.assertIsNone(gate["exhausted_at"])

    def test_official_research_mx_success_releases_only_temporary_dnd_and_drafts(self):
        task_id = self.add_gate("no_contact", "入 CRM 后没有可用联系人")
        AWS.EC.check = lambda email, check_mx=True: {
            "result": "通过",
            "mx_status": "ok",
            "note": "MX verified",
        }
        AWS.IOAI.generate = self.fake_ai

        def research(_website, _products):
            return {
                "website": "https://recovery.example",
                "contact_research_status": "contact_found",
                "errors": [],
                "contacts": [{
                    "name": "New Buyer",
                    "job_title": "Procurement Manager",
                    "email": "newbuyer@recovery.example",
                    "phone": None,
                    "whatsapp": None,
                    "source_type": "company_contact_page",
                    "source_url": "https://recovery.example/contact",
                    "source_text": "Procurement Manager newbuyer@recovery.example",
                    "verification_status": "likely",
                    "confidence": 0.8,
                    "role_reason": "procurement",
                }],
            }

        out = R.execute_one(task_id, research_fn=research)
        self.assertEqual(out["status"], "recovered")
        contact = self.conn.execute(
            "SELECT * FROM contacts WHERE email='newbuyer@recovery.example'"
        ).fetchone()
        self.assertEqual(contact["verify_result"], "通过")
        self.assertEqual(contact["email_mx"], 1)
        self.assertEqual(contact["is_do_not_send"], 0)
        outbox = self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",
            (out["draft"]["outbox_id"],),
        ).fetchone()
        self.assertEqual(outbox["status"], "awaiting_approval")
        self.assertIsNone(outbox["approved_at"])

    def test_registered_whatsapp_recovery_creates_approval_gated_draft(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,job_title,role_type,phone,whatsapp,
                 wa_lookup_status,source_type,source_url,confidence,
                 verification_status,is_primary,is_fallback,created_at,updated_at
               ) VALUES(
                 'PC-WA','PRO-R1','WA Buyer','Procurement Manager','procurement',
                 '+919111111111',NULL,'not_checked','company_contact_page',
                 'https://recovery.example/contact',.9,'accepted',1,0,?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,phone,whatsapp,
                 is_primary,is_fallback,is_do_not_send,source,verify_result,notes
               ) VALUES(
                 'CON-WA','CUS-R1','WA Buyer','Procurement Manager','采购',
                 '+919111111111',NULL,1,0,0,'Prospect Promotion','通过',
                 'Prospect PRO-R1 / contact PC-WA'
               )"""
        )
        self.conn.commit()
        task_id = self.add_gate("no_confirmed_whatsapp", "WhatsApp 未确认账号")
        AWS.IOAI.generate = self.fake_ai

        def queue_registered(conn, candidate_id, contact_id, force=False):
            self.assertEqual(candidate_id, "PRO-R1")
            self.assertEqual(contact_id, "PC-WA")
            stamp = db.now_str()
            conn.execute(
                """UPDATE prospect_contacts
                   SET whatsapp='+919111111111',wa_lookup_status='registered',
                       wa_checked_at=?,wa_lookup_source='test_bridge',updated_at=?
                   WHERE id='PC-WA'""",
                (stamp, stamp),
            )
            conn.execute(
                "UPDATE contacts SET whatsapp='+919111111111' WHERE id='CON-WA'"
            )
            return {
                "ok": True,
                "contact_id": "PC-WA",
                "status": "registered",
                "registered": True,
                "whatsapp": "+919111111111",
            }

        R.PWL.queue_contact = queue_registered
        out = R.execute_one(task_id)
        self.assertEqual(out["status"], "recovered")
        self.assertEqual(out["draft"]["channel"], "whatsapp")
        wa = self.conn.execute(
            "SELECT * FROM whatsapp_outbox WHERE id=?",
            (out["draft"]["outbox_id"],),
        ).fetchone()
        self.assertEqual(wa["status"], "awaiting_approval")
        self.assertEqual(wa["approval_status"], "awaiting_approval")
        self.assertIsNone(wa["approved_at"])
        self.assertIsNone(wa["scheduled_at"])
        self.assertIsNone(wa["executed_at"])

    def test_pending_whatsapp_lookup_waits_without_consuming_recovery_attempt(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,role_type,phone,wa_lookup_status,source_type,source_url,
                 confidence,verification_status,created_at,updated_at
               ) VALUES(
                 'PC-WA-PENDING','PRO-R1','general','+919222222222','not_checked',
                 'company_homepage','https://recovery.example/',.5,'discovered',?,?
               )""",
            (now, now),
        )
        self.conn.commit()
        task_id = self.add_gate("no_confirmed_whatsapp", "WhatsApp 未确认账号")

        def queue_pending(conn, candidate_id, contact_id, force=False):
            self.assertEqual(candidate_id, "PRO-R1")
            self.assertEqual(contact_id, "PC-WA-PENDING")
            return {
                "ok": True, "contact_id": contact_id, "status": "pending",
                "job_id": "JOB-PENDING",
            }

        R.PWL.queue_contact = queue_pending
        before = TGS.current_gate(self.conn, task_id)
        out = R.execute_one(task_id)
        after = TGS.current_gate(self.conn, task_id)
        self.assertEqual(out["status"], "waiting_external_verification")
        self.assertFalse(out["attempt_advanced"])
        self.assertEqual(before["attempt_count"], after["attempt_count"])
        self.assertEqual(after["last_result"], "wa_lookup_pending")
        self.assertIsNotNone(after["next_check_at"])
        task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(task["due_date"], after["next_check_at"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

    def test_inconclusive_whatsapp_result_retries_soon_and_counts_only_completed_check(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,role_type,phone,wa_lookup_status,source_type,source_url,
                 confidence,verification_status,created_at,updated_at
               ) VALUES(
                 'PC-WA-UNKNOWN','PRO-R1','general','+919333333333','unavailable',
                 'company_homepage','https://recovery.example/',.5,'discovered',?,?
               )""",
            (now, now),
        )
        self.conn.commit()
        task_id = self.add_gate("no_confirmed_whatsapp", "WhatsApp 未确认账号")

        def queue_retry(conn, candidate_id, contact_id, force=False):
            self.assertEqual(contact_id, "PC-WA-UNKNOWN")
            return {
                "ok": True, "contact_id": contact_id, "status": "pending",
                "job_id": "JOB-RETRY",
            }

        R.PWL.queue_contact = queue_retry
        out = R.execute_one(task_id)
        gate = TGS.current_gate(self.conn, task_id)
        self.assertEqual(out["status"], "waiting_external_verification")
        self.assertFalse(out["attempt_advanced"])
        self.assertEqual(gate["attempt_count"], 0)
        self.assertEqual(gate["last_result"], "wa_lookup_retry_after_unavailable")
        self.assertIsNotNone(gate["next_check_at"])
        next_dt = __import__('datetime').datetime.fromisoformat(gate["next_check_at"])
        delta = next_dt - __import__('datetime').datetime.now()
        self.assertGreater(delta.total_seconds(), 22 * 3600)
        self.assertLess(delta.total_seconds(), 26 * 3600)
        task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(task["due_date"], gate["next_check_at"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_failed_third_recovery_exhausts_without_outbox(self):
        task_id = self.add_gate("no_contact", "入 CRM 后没有可用联系人")
        self.conn.execute(
            """UPDATE task_gates
               SET schedule_version='gate-recovery-v1',attempt_count=2,max_attempts=3,
                   next_check_at='2000-01-01 00:00:00',
                   last_recovery_at='1999-01-01 00:00:00',
                   last_result='still_blocked',exhausted_at=NULL
               WHERE task_id=? AND status='open'""",
            (task_id,),
        )
        self.conn.commit()

        out = R.execute_one(
            task_id,
            research_fn=lambda website, products: {
                "website": website,
                "contact_research_status": "no_contact_found",
                "errors": [],
                "contacts": [],
            },
        )
        self.assertEqual(out["status"], "still_blocked")
        gate = TGS.current_gate(self.conn, task_id)
        self.assertEqual(gate["attempt_count"], 3)
        self.assertIsNone(gate["next_check_at"])
        self.assertIsNotNone(gate["exhausted_at"])
        self.assertEqual(gate["final_disposition"], "paused_manual_review")
        self.assertIsNotNone(gate["finalized_at"])
        self.assertIsNotNone(gate["last_research_at"])
        self.assertIsNotNone(gate["next_retry_at"])
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM customers WHERE id='CUS-R1'"
            ).fetchone()["status"],
            "暂停",
        )
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        self.assertEqual(task["processing_state"], "needs_human")
        self.assertIsNone(task["due_date"])
        self.assertIsNone(task["next_worker_at"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            0,
        )

    def test_repeated_research_exhausted_never_calls_web_research(self):
        task_id = self.add_gate(
            "repeated_research_exhausted",
            "重复研究已耗尽",
        )
        called = {"research": 0}

        def forbidden(*args, **kwargs):
            called["research"] += 1
            raise AssertionError("web research must not run")

        out = R.execute_one(task_id, research_fn=forbidden)
        self.assertEqual(out["status"], "still_blocked")
        self.assertEqual(called["research"], 0)
        self.assertEqual(TGS.current_gate(self.conn, task_id)["attempt_count"], 1)

    def test_shadow_batch_is_read_only(self):
        task_id = self.add_gate("no_contact", "入 CRM 后没有可用联系人")
        before = {
            "attempt": TGS.current_gate(self.conn, task_id)["attempt_count"],
            "contacts": self.conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],
            "email_outbox": self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            "wa_outbox": self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
        }
        out = R.process_batch(5, mode="shadow")
        after = {
            "attempt": TGS.current_gate(self.conn, task_id)["attempt_count"],
            "contacts": self.conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],
            "email_outbox": self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            "wa_outbox": self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
        }
        self.assertEqual(before, after)
        self.assertEqual(out["mode"], "shadow")
        self.assertEqual(out["summary"]["would_approve"], 0)
        self.assertEqual(out["summary"]["would_schedule"], 0)
        self.assertEqual(out["summary"]["would_send"], 0)


if __name__ == "__main__":
    unittest.main()
