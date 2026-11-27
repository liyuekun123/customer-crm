import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import referral_workflow_service as RFS
import email_followup_service as EFS
import task_work_service as TWS


class ReferralWorkflowTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp()
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = "2026-09-28 21:30:00"
        self.conn.execute(
            """INSERT INTO customers(id,name,domain,country,status,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?)""",
            ("CUS-RF1","Cromaster Indústria e Comércio Ltda.","cromaster.com.br","Brazil","已回复",now,now),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,whatsapp,is_primary,notes)
               VALUES(?,?,?,?,?,?,?,?)""",
            ("CON-SRC","CUS-RF1","Cromaster WhatsApp","Commercial","commercial","+5511984891076",1,"General WA entry"),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        os.unlink(self.path)

    def _event(self, eid, body, created, channel="whatsapp", attachments=None):
        self.conn.execute(
            """INSERT INTO events(id,customer_id,contact_id,channel,direction,event_type,
              occurred_at_bj,body,attachments,source,source_hash,created_at)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (eid,"CUS-RF1","CON-SRC",channel,"in","客户回复",created,body,
             json.dumps(attachments,ensure_ascii=False) if attachments is not None else None,
             "test",eid+"-hash",created),
        )
        self.conn.commit()

    def _review_task(self, tid, eid):
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,event_id,action,due_date,status,created_at,
               kind,priority,note,updated_at,is_send)
               VALUES(?,?,?,?,?,'open',?,'reply_review','B','review',?,0)""",
            (tid,"CUS-RF1",eid,"处理新回复","2026-09-28 21:40:00","2026-09-28 21:40:00","2026-09-28 21:40:00"),
        )
        self.conn.commit()

    def _mx_ok(self, email, check_mx=True):
        return {
            "email": email, "local": email.split("@")[0], "domain": email.split("@")[1],
            "syntax_ok": True, "is_public": False, "is_placeholder": False,
            "mx_status": "ok", "mx_records": ["mx.example"], "result": "通过", "note": "MX 可达",
        }

    def test_whatsapp_split_referral_auto_creates_contact_task_but_defers_draft_to_provider_worker(self):
        self._event("EVT-A","Please get in touch with Matheus.","2026-09-28 21:38:00")
        self._event(
            "EVT-CARD","Shared contact: Cromaster Compras","2026-09-28 21:38:30",
            attachments=[{"type":"contact_card","contactName":"Cromaster Compras","phoneE164":"5511999998877"}],
        )
        self._event("EVT-B","e-mail: matheus@cromaster.com.br","2026-09-28 21:39:00")
        self._review_task("TSK-RF1","EVT-B")
        with patch.object(RFS.EC,"check",side_effect=self._mx_ok):
            out = RFS.process_customer_referral(
                self.conn,customer_id="CUS-RF1",source_channel="whatsapp",
                source_event_id="EVT-B",source_contact_id="CON-SRC",
                source_inbound_id="WAI-TEST",review_task_id="TSK-RF1",
            )
        self.conn.commit()
        self.assertTrue(out["handled"])
        self.assertEqual(out["status"],"auto_applied_no_draft")
        self.assertEqual(out["draft_status"],"queued_provider")
        self.assertTrue(out["contact_created"])
        contact = self.conn.execute("SELECT * FROM contacts WHERE id=?",(out["contact_id"],)).fetchone()
        self.assertEqual(contact["name"],"Matheus")
        self.assertEqual(contact["email"],"matheus@cromaster.com.br")
        self.assertEqual(contact["role_class"],"procurement")
        self.assertEqual(contact["whatsapp"],"+5511999998877")
        self.assertEqual(contact["verify_result"],"通过")
        self.assertEqual(contact["is_primary"],1)
        self.assertEqual(self.conn.execute("SELECT is_primary FROM contacts WHERE id='CON-SRC'").fetchone()[0],0)
        task = self.conn.execute("SELECT * FROM tasks WHERE id='TSK-RF1'").fetchone()
        self.assertEqual(task["kind"],"action")
        self.assertEqual(task["is_send"],1)
        self.assertIn("Matheus",task["action"])
        self.assertEqual(task["task_type"],"referral_followup")
        self.assertEqual(task["auto_policy"],"prepare_referral")
        self.assertEqual(task["processing_state"],"idle")
        self.assertIn("referral_contact_id=",task["note"])
        self.assertIsNone(out["email_outbox_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        referral = self.conn.execute("SELECT * FROM referral_detection WHERE id=?",(out["detection_id"],)).fetchone()
        self.assertEqual(referral["referred_phone"],"5511999998877")
        self.assertEqual(referral["status"],"auto_applied_no_draft")
        self.assertIn("真实 AI Provider",referral["note"])

    def test_phone_only_whatsapp_referral_merges_lookup_and_handoffs_to_provider_draft(self):
        self._event("EVT-WA-P1", "Please contact with him", "2026-09-28 21:51:00")
        self._event("EVT-WA-P2", "His name , Naser Ahmed , managing Director", "2026-09-28 21:52:00")
        self._event(
            "EVT-WA-P3", "Shared contact", "2026-09-28 21:53:00",
            attachments=[{"type":"contact_card","contactName":"Naser Ahmed","phoneE164":"8801718277222"}],
        )
        out = RFS.process_customer_referral(
            self.conn, customer_id="CUS-RF1", source_channel="whatsapp",
            source_event_id="EVT-WA-P3", source_contact_id="CON-SRC",
            source_inbound_id="WAI-PHONE", review_task_id=None,
        )
        self.conn.commit()
        self.assertEqual(out["status"], "needs_review")
        self.assertEqual(out["referred_phone"], "8801718277222")
        # Simulate a duplicate detection fragment produced by another message in
        # the same referral sequence. The lookup stage must merge it first.
        base = dict(self.conn.execute(
            "SELECT * FROM referral_detection WHERE id=?", (out["detection_id"],)
        ).fetchone())
        self.conn.execute(
            """INSERT INTO referral_detection(
                 id,customer_id,source_channel,source_event_id,source_contact_id,source_inbound_id,
                 fingerprint,referred_name,referred_email,referred_phone,referred_role,confidence,
                 domain_match,explicit_referral,status,evidence_json,note,created_at,updated_at
               ) VALUES('REF-DUP','CUS-RF1','whatsapp','EVT-WA-P2','CON-SRC','WAI-DUP',
                 'dup-fp','with him His',NULL,'8801718277222','Referred contact',0.9,
                 0,1,'needs_review',?,'duplicate fragment','2026-09-28 21:54:00','2026-09-28 21:54:00')""",
            (base["evidence_json"],),
        )
        self.conn.commit()

        pending = {
            "ok": True, "id": "JOB-RF-WA", "phoneE164": "8801718277222",
            "state": "pending", "status": "pending", "registered": None,
        }
        with patch.object(RFS, "get_conn", side_effect=lambda: db.get_conn(self.path)), \
             patch.object(RFS.WSC, "create_phone_lookup", return_value=pending):
            queued = RFS.sync_phone_only_referrals(limit=10)
        self.assertEqual(queued["checked"], 1)
        self.assertEqual(queued["pending"], 1)
        rows = [dict(r) for r in self.conn.execute(
            "SELECT * FROM referral_detection WHERE referred_phone='8801718277222' ORDER BY id"
        ).fetchall()]
        canonical = next(x for x in rows if x["status"] == "wa_lookup_pending")
        self.assertEqual(canonical["referred_name"], "Naser Ahmed")
        self.assertEqual(canonical["referred_role"], "Management")
        self.assertEqual(sum(1 for x in rows if x["status"] == "duplicate_closed"), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

        registered = {
            "ok": True, "id": "JOB-RF-WA", "phoneE164": "8801718277222",
            "state": "completed", "status": "registered", "registered": True,
            "result": {"source": "whatsapp_web", "verification": "chat_identity"},
        }
        with patch.object(RFS, "get_conn", side_effect=lambda: db.get_conn(self.path)), \
             patch.object(RFS.WSC, "phone_lookup", return_value=registered):
            synced = RFS.sync_phone_only_referrals(limit=10)
        self.assertEqual(synced["registered"], 1)
        canonical = dict(self.conn.execute(
            "SELECT * FROM referral_detection WHERE id=?", (canonical["id"],)
        ).fetchone())
        self.assertEqual(canonical["status"], "auto_applied_no_draft")
        contact = dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id=?", (canonical["contact_id"],)
        ).fetchone())
        self.assertEqual(contact["name"], "Naser Ahmed")
        self.assertEqual(contact["role_class"], "management")
        self.assertEqual(contact["phone"], "+8801718277222")
        self.assertEqual(contact["whatsapp"], "+8801718277222")
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (canonical["task_id"],)
        ).fetchone())
        self.assertEqual(task["task_type"], "referral_followup")
        self.assertEqual(json.loads(task["policy_json"])["channel"], "whatsapp")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

        provider_result = {
            "summary": "Referral first contact",
            "draft_strategy": "referral",
            "personalization_basis": ["customer referral"],
            "focus_products": [],
            "suggested_subject": "",
            "suggested_body": "",
            "suggested_message": (
                "Hello Naser, a colleague at Cromaster suggested I contact you. "
                "I’m Alex Li from Qingdao Luoke Chemical in China. "
                "Do you handle raw-material purchasing or technical evaluation, "
                "or could you connect me with the right colleague?"
            ),
            "confidence": 0.95,
            "risk_flags": [],
        }
        import email_ai_provider as AIP
        with patch.object(AIP, "provider_status", return_value={
                "configured": True, "mode": "codex", "effective_model": "gpt-test",
                "initial_outreach_prompt_version": "initial-test",
             }), patch.object(AIP, "generate_initial_outreach", return_value=provider_result):
            drafted = TWS._generate_referral_draft(self.conn, canonical["task_id"])
        self.conn.commit()
        self.assertTrue(drafted["created_draft"], drafted)
        self.assertEqual(drafted["channel"], "whatsapp")
        wa = dict(self.conn.execute(
            "SELECT * FROM whatsapp_outbox WHERE id=?", (drafted["outbox_id"],)
        ).fetchone())
        self.assertEqual(wa["status"], "awaiting_approval")
        self.assertEqual(wa["approval_status"], "awaiting_approval")
        self.assertEqual(wa["phone_e164"], "8801718277222")
        self.assertIsNone(wa["approved_at"])
        self.assertIsNone(wa["executed_at"])

    def test_phone_only_referral_not_registered_goes_to_auto_research_not_human(self):
        self._event(
            "EVT-WA-NO", "Please contact him. Shared contact", "2026-09-28 22:00:00",
            attachments=[{"type":"contact_card","contactName":"MD.SIR","phoneE164":"8801913399399"}],
        )
        out = RFS.process_customer_referral(
            self.conn, customer_id="CUS-RF1", source_channel="whatsapp",
            source_event_id="EVT-WA-NO", source_contact_id="CON-SRC",
            source_inbound_id="WAI-NO", review_task_id=None,
        )
        self.conn.commit()
        self.assertEqual(out["status"], "needs_review")
        terminal = {
            "ok": True, "id": "JOB-NO", "phoneE164": "8801913399399",
            "state": "completed", "status": "not_registered", "registered": False,
            "result": {"source": "whatsapp_web"},
        }
        with patch.object(RFS, "get_conn", side_effect=lambda: db.get_conn(self.path)), \
             patch.object(RFS.WSC, "create_phone_lookup", return_value=terminal):
            result = RFS.sync_phone_only_referrals(limit=10)
        self.assertEqual(result["research"], 1)
        detection = dict(self.conn.execute(
            "SELECT * FROM referral_detection WHERE id=?", (out["detection_id"],)
        ).fetchone())
        self.assertEqual(detection["status"], "needs_research")
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (detection["task_id"],)
        ).fetchone())
        self.assertEqual(task["task_type"], "contact_research")
        self.assertEqual(task["processing_state"], "idle")
        self.assertNotEqual(task["processing_state"], "needs_human")
        self.assertEqual(task["is_send"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_hard_stopped_customer_records_referral_but_creates_no_draft(self):
        self.conn.execute(
            "UPDATE customers SET status='不再开发' WHERE id='CUS-RF1'"
        )
        self.conn.commit()
        self._event(
            "EVT-STOP-RF",
            "Please get in touch with Maria Silva. maria.silva@cromaster.com.br",
            "2026-09-28 21:50:00",
            channel="email",
        )
        self._review_task("TSK-RF-STOP", "EVT-STOP-RF")

        with patch.object(RFS.EC, "check", side_effect=self._mx_ok):
            out = RFS.process_customer_referral(
                self.conn,
                customer_id="CUS-RF1",
                source_channel="email",
                source_event_id="EVT-STOP-RF",
                source_contact_id="CON-SRC",
                source_inbound_id=None,
                review_task_id="TSK-RF-STOP",
            )
        self.conn.commit()

        self.assertTrue(out["handled"])
        self.assertEqual(out["status"], "auto_applied_no_draft")
        self.assertTrue(out["contact_id"])
        self.assertTrue(out["task_id"])
        self.assertIsNone(out["email_outbox_id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE customer_id='CUS-RF1'"
            ).fetchone()[0],
            0,
        )

    def test_email_referral_same_domain_is_auto_applied_and_idempotent(self):
        self._event("EVT-C","Please get in touch with Maria Silva. maria.silva@cromaster.com.br","2026-09-28 22:00:00",channel="email")
        self._review_task("TSK-RF2","EVT-C")
        with patch.object(RFS.EC,"check",side_effect=self._mx_ok):
            first = RFS.process_customer_referral(
                self.conn,customer_id="CUS-RF1",source_channel="email",
                source_event_id="EVT-C",source_contact_id="CON-SRC",
                source_inbound_id=None,review_task_id="TSK-RF2",
            )
            second = RFS.process_customer_referral(
                self.conn,customer_id="CUS-RF1",source_channel="email",
                source_event_id="EVT-C",source_contact_id="CON-SRC",
                source_inbound_id=None,review_task_id="TSK-RF2",
            )
        self.conn.commit()
        self.assertEqual(first["referred_email"],"maria.silva@cromaster.com.br")
        self.assertTrue(second["duplicate"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM contacts WHERE lower(email)='maria.silva@cromaster.com.br'").fetchone()[0],1
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM referral_detection WHERE source_event_id='EVT-C'").fetchone()[0],1
        )

    def test_later_contact_card_enriches_existing_referral_without_second_draft(self):
        self._event("EVT-A","Please get in touch with Matheus.","2026-09-28 21:38:00")
        self._event("EVT-B","e-mail: matheus@cromaster.com.br","2026-09-28 21:39:00")
        self._review_task("TSK-RF3","EVT-B")
        with patch.object(RFS.EC,"check",side_effect=self._mx_ok):
            first = RFS.process_customer_referral(
                self.conn,customer_id="CUS-RF1",source_channel="whatsapp",
                source_event_id="EVT-B",source_contact_id="CON-SRC",
                source_inbound_id="WAI-B",review_task_id="TSK-RF3",
            )
        self.assertEqual(first["status"],"auto_applied_no_draft")
        self.assertEqual(first["draft_status"],"queued_provider")
        first_detection = first["detection_id"]
        first_draft = first["email_outbox_id"]
        self.assertIsNone(first_draft)
        self._event(
            "EVT-CARD-LATE","Shared contact: Cromaster Compras","2026-09-28 21:40:00",
            attachments=[{"type":"contact_card","contactName":"Cromaster Compras","phoneE164":"5511999998877"}],
        )
        with patch.object(RFS.EC,"check",side_effect=self._mx_ok):
            enriched = RFS.process_customer_referral(
                self.conn,customer_id="CUS-RF1",source_channel="whatsapp",
                source_event_id="EVT-CARD-LATE",source_contact_id="CON-SRC",
                source_inbound_id="WAI-CARD",review_task_id=None,
            )
        self.conn.commit()
        self.assertTrue(enriched["duplicate"])
        self.assertTrue(enriched["evidence_enriched"])
        self.assertEqual(enriched["detection_id"],first_detection)
        self.assertEqual(enriched["email_outbox_id"],first_draft)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM referral_detection").fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],1)
        det = self.conn.execute("SELECT * FROM referral_detection WHERE id=?",(first_detection,)).fetchone()
        evidence = json.loads(det["evidence_json"])
        self.assertIn("EVT-CARD-LATE",evidence["event_ids"])
        self.assertEqual(det["referred_phone"],"5511999998877")
        contact = self.conn.execute("SELECT * FROM contacts WHERE id=?",(enriched["contact_id"],)).fetchone()
        self.assertEqual(contact["whatsapp"],"+5511999998877")

    def test_new_referral_task_is_structured(self):
        self._event(
            "EVT-RF-STRUCT",
            "Please contact Buyer. buyer@cromaster.com.br",
            "2026-09-28 22:05:00",
            channel="email",
        )
        task_id = RFS._task(
            self.conn,
            "CUS-RF1",
            "EVT-RF-STRUCT",
            None,
            {"name": "Buyer", "email": "buyer@cromaster.com.br"},
            "explicit referral",
        )
        self.conn.commit()
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        self.assertEqual(task["task_type"], "referral_followup")
        self.assertEqual(task["rule_version"], "task-rule-v1")
        self.assertEqual(task["trigger_type"], "customer_referral")
        self.assertEqual(task["source_event_id"], "EVT-RF-STRUCT")
        self.assertEqual(task["auto_policy"], "prepare_referral")
        self.assertEqual(task["requires_approval"], 1)
        self.assertEqual(
            json.loads(task["policy_json"])["on_no_contact"], "research_contact"
        )

    def test_referral_detection_is_not_blocked_by_approval_cap_before_provider_worker(self):
        now = db.now_str()
        for i in range(10):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"EML-RF-CAP-{i}", "CUS-RF1", f"cap{i}@example.com",
                    "cap", "body", f"rf-cap-{i}", now, now,
                ),
            )
        self.conn.commit()
        self._event(
            "EVT-RF-CAP",
            "Please contact Maria Silva. maria.silva@cromaster.com.br",
            "2026-09-28 22:08:00",
            channel="email",
        )
        self._review_task("TSK-RF-CAP", "EVT-RF-CAP")

        with patch.object(RFS.EC, "check", side_effect=self._mx_ok):
            out = RFS.process_customer_referral(
                self.conn,
                customer_id="CUS-RF1",
                source_channel="email",
                source_event_id="EVT-RF-CAP",
                source_contact_id="CON-SRC",
                source_inbound_id=None,
                review_task_id="TSK-RF-CAP",
            )
        self.conn.commit()

        self.assertTrue(out["handled"])
        self.assertEqual(out["status"], "auto_applied_no_draft")
        self.assertEqual(out["draft_status"], "queued_provider")
        self.assertIsNone(out["draft_block_reason"])
        self.assertIsNone(out["email_outbox_id"])
        self.assertIsNone(out["approval_budget"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            10,
        )
        detection = self.conn.execute(
            "SELECT status,note FROM referral_detection WHERE id=?",
            (out["detection_id"],),
        ).fetchone()
        self.assertEqual(detection["status"], "auto_applied_no_draft")
        self.assertIn("General Worker", detection["note"])

    def test_referral_worker_uses_real_provider_path_and_creates_fresh_awaiting_approval_draft(self):
        self._event(
            "EVT-RF-AI",
            "Please contact Maria Silva in purchasing. maria.silva@cromaster.com.br",
            "2026-09-28 22:09:00",
            channel="email",
        )
        self._review_task("TSK-RF-AI", "EVT-RF-AI")
        with patch.object(RFS.EC, "check", side_effect=self._mx_ok):
            detected = RFS.process_customer_referral(
                self.conn, customer_id="CUS-RF1", source_channel="email",
                source_event_id="EVT-RF-AI", source_contact_id="CON-SRC",
                source_inbound_id=None, review_task_id="TSK-RF-AI",
            )
        self.conn.commit()
        self.assertEqual(detected["status"], "auto_applied_no_draft")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

        context = TWS.load_task_context(self.conn, detected["task_id"])
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertEqual(classification["inferred_task_type"], "referral_followup")
        self.assertEqual(plan["action"], "would_prepare_referral_draft")
        self.assertTrue(plan["requires_provider"])

        provider_result = {
            "summary": "基于真实转介证据给新联系人准备首次联系",
            "focus_products": [],
            "suggested_subject": "Re: Introduction via your colleague",
            "suggested_body": (
                "Dear Maria,\n\nA colleague at Cromaster shared your contact with me. "
                "I’m Alex Li from Qingdao Luoke Chemical in China. "
                "May I ask whether you handle polymer-additive sourcing or technical evaluation?"
            ),
            "confidence": 0.93,
            "risk_flags": [],
        }
        with patch.object(EFS.AIP, "generate_followup", return_value=provider_result):
            generated = TWS._generate_referral_draft(self.conn, detected["task_id"])
        self.conn.commit()
        self.assertTrue(generated["created_draft"])
        self.assertTrue(generated["outbox_id"])
        draft = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (generated["outbox_id"],)
        ).fetchone())
        self.assertEqual(draft["status"], "awaiting_approval")
        self.assertEqual(draft["approval_status"], "awaiting_approval")
        self.assertEqual(draft["to_addr"], "maria.silva@cromaster.com.br")
        self.assertFalse(draft["subject"].lower().startswith("re:"))
        self.assertIn("A colleague at Cromaster", draft["body_text"])
        detection = dict(self.conn.execute(
            "SELECT * FROM referral_detection WHERE id=?", (detected["detection_id"],)
        ).fetchone())
        self.assertEqual(detection["status"], "auto_applied_draft")
        self.assertEqual(detection["email_outbox_id"], generated["outbox_id"])

    def test_cross_domain_referral_requires_review_and_does_not_create_contact(self):
        self._event("EVT-D","Please contact John Smith. john.smith@gmail.com","2026-09-28 22:10:00",channel="email")
        out = RFS.process_customer_referral(
            self.conn,customer_id="CUS-RF1",source_channel="email",
            source_event_id="EVT-D",source_contact_id="CON-SRC",
            source_inbound_id=None,review_task_id=None,
        )
        self.conn.commit()
        self.assertTrue(out["handled"])
        self.assertEqual(out["status"],"needs_review")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM contacts WHERE lower(email)='john.smith@gmail.com'").fetchone()[0],0
        )
        row = self.conn.execute("SELECT * FROM referral_detection WHERE id=?",(out["detection_id"],)).fetchone()
        self.assertEqual(row["domain_match"],0)
        self.assertEqual(row["status"],"needs_review")


if __name__ == "__main__":
    unittest.main()
