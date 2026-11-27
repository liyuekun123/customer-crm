"""Real temporary CRM + knowledge index, original HTTP approval path, no transport."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
import customer_knowledge_projection as PROJECTION
import customer_knowledge_service as KNOWLEDGE
import email_outbox_service as EOS
import lanjing_initial_outreach_service as FIRST
import luoke_business_context as LBC
import router_email as ROUTES
import router_write as CONTACT_ROUTES


class LanjingInitialOutreachTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "lanjing_crm.db"
        self.knowledge = Path(self.temp.name) / "customer_knowledge.db"
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.executescript("""
            CREATE TABLE lanjing_company_configuration(company_id TEXT PRIMARY KEY,sender_email TEXT);
            INSERT INTO lanjing_company_configuration VALUES('LANJING','alex@lanjingchemical.com');
            CREATE TABLE lanjing_history_links(lanjing_customer_id TEXT,legacy_customer_id TEXT);
            INSERT INTO customers(id,name,domain,country,tz,status,excluded)
              VALUES('CUS-0001','Example Polymer','example.test','India','Asia/Kolkata','待开发',0);
            INSERT INTO lanjing_history_links VALUES('CUS-0001','CUS-0104');
            INSERT INTO products(code,name,cas,category,applications,aliases,source)
              VALUES('AO-168','AO-168','','AO','polymer additives','[]','catalog fixture');
        """)
        patcher = patch.object(db, "DB_PATH", str(self.path))
        patcher.start(); self.addCleanup(patcher.stop)
        with sqlite3.connect(self.knowledge) as k:
            k.executescript(PROJECTION.SCHEMA)
            k.execute("INSERT INTO customer_identity(identity_id,legacy_customer_id,name,normalized_name,domain) "
                      "VALUES('KID:CUS-0104','CUS-0104','Example Polymer','examplepolymer','example.test')")
            k.execute("INSERT INTO contact_identity(identity_id,customer_identity_id,legacy_contact_id,name,role,business_email,last_verified_at) "
                      "VALUES('KID:CON-0042','KID:CUS-0104','CON-0042','Buyer','Purchasing','buyer@example.test','2026-09-01')")
            k.execute("INSERT INTO knowledge_evidence(evidence_id,customer_identity_id,legacy_record_type,legacy_record_id,evidence_kind,channel,direction,summary,product_codes_json) "
                      "VALUES('LUOKE:EVT-01','KID:CUS-0104','events','EVT-01','customer_reply','email','in','Asked about AO-168','[\"AO-168\"]')")
        for target, value in ((LBC, "lanjing"),):
            patcher = patch.object(target, "PUBLIC_BRAND", value)
            patcher.start(); self.addCleanup(patcher.stop)
        company = {**LBC.COMPANY, "short_name": "Qingdao Lanjing Chemical",
                   "sender_email": "alex@lanjingchemical.com"}
        patcher = patch.object(LBC, "COMPANY", company)
        patcher.start(); self.addCleanup(patcher.stop)
        for key in ("EMAIL_SIGNATURE_TEXT", "EMAIL_SIGNATURE_HTML"):
            patcher = patch.object(LBC, key, getattr(LBC, "_LANJING_" + key))
            patcher.start(); self.addCleanup(patcher.stop)
        # Production startup seeds the canonical signature before approvals.
        # Reproduce that prerequisite in this isolated HTTP fixture.
        self.conn.execute(
            """INSERT OR REPLACE INTO email_signature_settings(
                 company_id,signature_text,signature_html,show_logo,version,
                 updated_at,updated_by
               ) VALUES('LANJING',?,?,1,1,'2026-10-23 00:00:00','test')""",
            (LBC.EMAIL_SIGNATURE_TEXT,LBC.EMAIL_SIGNATURE_HTML),
        )
        self.conn.commit()
        patcher = patch.object(KNOWLEDGE, "TARGET_FILE", self.knowledge)
        patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch.object(FIRST.IOAI.AIP, "provider_status", return_value={
            "configured": True, "mode": "codex", "effective_model": "fixture-model"})
        patcher.start(); self.addCleanup(patcher.stop)
        self.provider = patch.object(FIRST.IOAI.AIP, "generate_initial_outreach", return_value={
            "suggested_subject": "Additional source for polymer additives",
            "suggested_body": "Dear Buyer,\n\nI'm Alex Li from Qingdao Lanjing Chemical in China. "
                              "AO-168 may be a relevant sourcing option. Could you connect me with "
                              "the colleague responsible for purchasing polymer additives?",
            "suggested_message": "Hello, I'm Alex Li from Qingdao Lanjing Chemical in China. "
                                 "Could you connect me with the colleague responsible for polymer additives?",
            "focus_products": ["AO-168"], "confidence": 0.9, "risk_flags": [],
            "personalization_basis": ["LUOKE:EVT-01"],
        })
        self.mock_provider = self.provider.start(); self.addCleanup(self.provider.stop)
        patcher = patch.object(ROUTES, "get_conn", side_effect=self.open_conn)
        patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch.object(CONTACT_ROUTES, "get_conn", side_effect=self.open_conn)
        patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch.object(CONTACT_ROUTES.EC, "check", return_value={
            "result": "通过", "mx_status": "ok", "mx_records": ["10 mail.example.test."], "note": "MX 可达"})
        self.mock_check = patcher.start(); self.addCleanup(patcher.stop)
        self.transport = patch.object(ROUTES.EMC, "health")
        self.mock_transport = self.transport.start(); self.addCleanup(self.transport.stop)
        app = FastAPI(); app.include_router(ROUTES.router); app.include_router(CONTACT_ROUTES.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def open_conn(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def stage(self):
        result = self.client.post("/api/customers/CUS-0001/initial-outreach-contacts", json={
            "legacy_contact_id": "CON-0042", "email": "buyer@example.test"})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["contact_id"]

    def verified_contact(self):
        cid = self.stage()
        result = self.client.post(f"/api/contacts/{cid}/verify", json={"check_mx": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["result"]["email_mx"], 1)
        self.assertEqual(result.json()["result"]["mx_hosts"], ["10 mail.example.test."])
        return cid

    def test_original_verifier_no_mx_blocks_initial_outreach(self):
        cid = self.stage()
        self.mock_check.return_value = {"result": "无MX", "mx_status": "none", "mx_records": [], "note": "No MX"}
        result = self.client.post(f"/api/contacts/{cid}/verify", json={"check_mx": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["result"]["email_mx"], 0)
        self.assertTrue(result.json()["result"]["auto_dnd"])
        self.assertEqual(self.generate(cid).status_code, 409)
        self.mock_provider.assert_not_called()

    def test_original_verifier_dns_error_is_not_accepted(self):
        cid = self.stage()
        self.mock_check.return_value = {"result": "待核验", "mx_status": "error", "mx_records": [], "note": "DNS timeout"}
        result = self.client.post(f"/api/contacts/{cid}/verify", json={"check_mx": True})
        self.assertIsNone(result.json()["result"]["email_mx"])
        self.assertFalse(self.client.get("/api/customers/CUS-0001/initial-outreach-readiness").json()["ready"])

    def test_original_bulk_verification_preserves_manual_do_not_send(self):
        cid = self.stage()
        self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id=?", (cid,)); self.conn.commit()
        result = self.client.post("/api/customers/CUS-0001/verify-emails", json={"check_mx": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["items"][0]["email_mx"], 1)
        self.assertEqual(self.conn.execute("SELECT is_do_not_send FROM contacts WHERE id=?", (cid,)).fetchone()[0], 1)
        self.assertEqual(self.generate(cid).status_code, 409)

    def generate(self, contact_id):
        return self.client.post("/api/customers/CUS-0001/generate-initial-outreach", json={"contact_id": contact_id})

    def block_address(self):
        with sqlite3.connect(self.knowledge) as k:
            k.execute("INSERT INTO contact_restrictions(restriction_id,customer_identity_id,channel,address,category,severity,evidence_ref) "
                      "VALUES('DNC-1','KID:CUS-0104','email','buyer@example.test','bounce','hard_block','EVT-DNC')")

    def test_readiness_does_not_write_or_inherit_old_contact_verification(self):
        result = self.client.get("/api/customers/CUS-0001/initial-outreach-readiness")
        self.assertEqual(result.status_code, 200, result.text)
        state = result.json()
        self.assertFalse(state["ready"])
        self.assertEqual(state["catalog_count"], 1)
        self.assertEqual(state["matched_products"][0]["evidence_refs"][0]["legacy_record_id"], "EVT-01")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM contacts").fetchone()[0], 0)
        cid = self.stage()
        contact = dict(self.conn.execute("SELECT * FROM contacts WHERE id=?", (cid,)).fetchone())
        self.assertEqual(contact["verify_result"], "待核验")
        self.assertIsNone(contact["verified_at"])
        self.assertIsNone(contact["email_mx"])
        self.assertEqual(self.generate(cid).status_code, 409)
        self.mock_provider.assert_not_called()

    def test_staging_is_idempotent_and_cannot_invent_recipient(self):
        self.assertEqual(self.stage(), self.stage())
        result = self.client.post("/api/customers/CUS-0001/initial-outreach-contacts", json={
            "legacy_contact_id": "CON-0042", "email": "other@example.test"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM contacts").fetchone()[0], 1)

    def test_real_outbox_approval_and_idempotent_generation_without_send(self):
        cid = self.verified_contact()
        result = self.generate(cid)
        self.assertEqual(result.status_code, 200, result.text)
        eid = result.json()["outbox_id"]
        row = dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?", (eid,)).fetchone())
        self.assertEqual((row["status"], row["approval_status"]), ("awaiting_approval", "awaiting_approval"))
        self.assertTrue(row["send_at_beijing"])
        self.assertIsNone(row["in_reply_to"])
        self.assertEqual(json.loads(row["references_json"]), [])
        self.assertIn("LUOKE:EVT-01", row["ai_metadata_json"])
        self.assertEqual(self.generate(cid).json()["outbox_id"], eid)
        self.assertEqual(self.mock_provider.call_count, 1)
        task = dict(self.conn.execute("SELECT * FROM tasks WHERE id=?", (row["task_id"],)).fetchone())
        self.assertEqual(task["kind"], "waiting")
        self.assertIn("【无回复后续分支】", task["note"])
        response = self.client.post(f"/api/email-outbox/{eid}/approve", json={"expected_content_hash": row["content_hash"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.mock_transport.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        self.assertIsNone(self.conn.execute("SELECT first_touch_at FROM customers").fetchone()[0])

    def test_new_historical_restriction_blocks_approval_and_pre_send(self):
        result = self.generate(self.verified_contact())
        self.assertEqual(result.status_code, 200, result.text)
        eid = result.json()["outbox_id"]
        row = dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?", (eid,)).fetchone())
        self.block_address()
        result = self.client.post(f"/api/email-outbox/{eid}/approve", json={"expected_content_hash": row["content_hash"]})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertTrue(any("历史" in error for error in EOS.pre_send_errors(self.conn, row, "immediate")))
        self.mock_transport.assert_not_called()

    def test_blocked_address_cannot_be_staged(self):
        self.block_address()
        result = self.client.post("/api/customers/CUS-0001/initial-outreach-contacts", json={
            "legacy_contact_id": "CON-0042", "email": "buyer@example.test"})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM contacts").fetchone()[0], 0)

    def test_provider_error_is_atomic(self):
        cid = self.verified_contact()
        self.mock_provider.side_effect = RuntimeError("provider offline")
        self.assertEqual(self.generate(cid).status_code, 409)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0], 0)

    def test_operator_provider_pause_is_visible_and_never_retried(self):
        cid = self.verified_contact()
        with patch.object(FIRST.IOAI.AIP, "provider_status", return_value={
                "configured": True, "enabled": False, "paused": True, "mode": "codex"}):
            state = self.client.get("/api/customers/CUS-0001/initial-outreach-readiness").json()
            self.assertFalse(state["ready"])
            self.assertTrue(any("已暂停" in x for x in state["blockers"]))
            result = self.generate(cid)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIn("暂停", result.json()["detail"])
        self.mock_provider.assert_not_called()

    def test_copy_cannot_claim_an_old_lanjing_relationship(self):
        cid = self.verified_contact()
        self.mock_provider.return_value["suggested_body"] += " As we discussed, we already sent a quote."
        self.assertEqual(self.generate(cid).status_code, 409)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_contact_changed_during_generation_is_rechecked(self):
        cid = self.verified_contact()
        output = self.mock_provider.return_value
        def provider(context):
            self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id=?", (cid,))
            self.conn.commit()
            return output
        self.mock_provider.side_effect = provider
        self.assertEqual(self.generate(cid).status_code, 409)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0], 0)

    def test_new_customer_without_history_can_pass_suppression_lookup(self):
        self.conn.execute("DELETE FROM lanjing_history_links")
        self.conn.execute("UPDATE customers SET name='Brand New',domain='brand-new.test'")
        self.conn.execute("INSERT INTO contacts(id,customer_id,email,source,verify_result,email_mx,verified_at) "
                          "VALUES('CON-NEW','CUS-0001','buyer@brand-new.test','official source','通过',1,'2026-10-19')")
        self.conn.commit()
        errors = FIRST.approval_errors(self.conn, {"customer_id": "CUS-0001", "to_addr": "buyer@brand-new.test",
            "subject": "Introduction", "body_text": "Alex Li from Qingdao Lanjing Chemical in China."})
        self.assertEqual(errors, [])

    def test_legacy_cold_sales_draft_cannot_be_approved_after_new_role_policy(self):
        self.conn.execute("""INSERT INTO contacts(
              id,customer_id,email,role,email_type,source,
              verify_result,email_mx,verified_at,is_do_not_send)
          VALUES('CON-SALES-BAN','CUS-0001','sales@example.test',
                 'Procurement','general','official company contact',
                 '通过',1,'2026-11-24',0)""")
        self.conn.execute("""INSERT INTO tasks(
             id,customer_id,action,due_date,status,task_type)
             VALUES('TSK-COLD-SALES','CUS-0001','Synthetic approval',
                    '2026-11-24','open','first_touch')""")
        self.conn.commit()
        row={"customer_id":"CUS-0001","contact_id":"CON-SALES-BAN",
             "task_id":"TSK-COLD-SALES","to_addr":"sales@example.test",
             "cc":"","subject":"AO-168 supply for synthetic company",
             "body_text":"We supply AO-168 for polymer producers.",
             "references_json":"[]","in_reply_to":None,
             "reply_to_inbound_id":None}
        errors=FIRST.approval_errors(self.conn,row)
        self.assertTrue(any("Product Sales Inquiries" in e for e in errors),
                        errors)
        row["to_addr"]="export@example.test"
        errors=FIRST.approval_errors(self.conn,row)
        self.assertTrue(any("Product Sales Inquiries" in e for e in errors),
                        errors)

    def test_proven_inbound_quote_reply_skips_first_touch_only(self):
        cid = self.stage()  # Inbound contacts, unlike cold leads, are not MX-verified yet.
        self.conn.execute("""INSERT INTO email_inbound(
            id,imap_folder,imap_uid,kind,match_status,customer_id,contact_id,
            from_addr,message_id,subject)
            VALUES('INB-QUOTE','INBOX','331','reply','applied','CUS-0001',?,
                   'buyer@example.test','<client-msg-331>','AO-168 inquiry')""", (cid,))
        self.conn.commit()
        row = {"customer_id": "CUS-0001", "contact_id": cid,
               "to_addr": "buyer@example.test", "cc": "iris@lanjingchemical.com",
               "subject": "Re: AO-168 inquiry", "body_text": "Dear Buyer,\nThank you for your inquiry.",
               "in_reply_to": "<client-msg-331>",
               "references_json": '["<client-msg-331>"]',
               "ai_metadata_json": '{"commercial_projection":{"source_inbound_id":"INB-QUOTE"}}'}
        self.assertEqual(FIRST.approval_errors(self.conn, row), [])

        self.conn.execute("UPDATE email_inbound SET cc_json=? WHERE id='INB-QUOTE'",
                          ('["purchasing@example.test"]',))
        original_cc={**row, "reply_to_inbound_id":"INB-QUOTE",
                     "cc":"purchasing@example.test, iris@lanjingchemical.com"}
        self.assertEqual(FIRST.approval_errors(self.conn,original_cc),[])
        extra_cc={**original_cc,"cc":"purchasing@example.test, stranger@example.test"}
        self.assertEqual(FIRST.approval_errors(self.conn,extra_cc),[])
        self.assertEqual(FIRST.approval_errors(self.conn,{**original_cc,
            "to_addr":"different-purchaser@example.test",
            "cc":"purchasing@example.test, another-colleague@example.test"}),[])
        self.assertIn("请选择有效的澜晶联系人邮箱",
                      FIRST.approval_errors(self.conn,{**original_cc,"in_reply_to":"<wrong-id>"}))

        # A mismatched original message ID cannot claim an inbound thread.
        self.assertIn("联系人尚未完成澜晶邮箱核验",
                      FIRST.approval_errors(self.conn, {**row, "in_reply_to": "<wrong-id>"}))
        self.assertEqual(FIRST.approval_errors(self.conn, {**original_cc, "to_addr": "stranger@example.test"}), [])
        self.assertIn("请选择有效的澜晶联系人邮箱",
                      FIRST.approval_errors(self.conn, {**row, "to_addr": "stranger@example.test"}))
        self.assertTrue(any("邮箱格式无效" in x for x in FIRST.approval_errors(
            self.conn,{**original_cc,"cc":"broken-address"})))

        # Existing explicit suppression is not bypassed by a human-edited CC.
        self.conn.execute("INSERT INTO contacts(id,customer_id,email,source,is_do_not_send) "
                          "VALUES('CON-CC','CUS-0001','other-buyer@example.test','customer referral',1)")
        self.conn.commit()
        blocked_cc={**original_cc,"cc":"other-buyer@example.test"}
        self.assertIn("联系人已禁止发送",FIRST.approval_errors(self.conn,blocked_cc))

        # Suppression is still enforced even on the exact inbound thread.
        self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id=?", (cid,))
        self.conn.commit()
        self.assertIn("联系人已禁止发送", FIRST.approval_errors(self.conn, row))

    def test_manual_email_editor_allows_valid_to_cc_without_contact_staging(self):
        # User-specified recipients are different from autonomous first-touch
        # contact discovery. They still need human approval before any send.
        self.stage()
        response=self.client.post("/api/customers/CUS-0001/email-outbox",json={
            "to_addr":"alternate@polymerbuyer.net",
            "cc":"purchasing@polymerbuyer.net, iris@lanjingchemical.com",
            "subject":"Product information",
            "body_text":"Dear Purchasing Team,\\nI am Alex Li from Qingdao Lanjing Chemical "
                        "in China. We can discuss polymer additives.\\nBest regards,"
        })
        self.assertEqual(response.status_code,200,response.text)
        mail=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                    (response.json()["id"],)).fetchone())
        self.assertIsNone(mail["approved_at"])
        self.assertIsNone(mail["sent_at"])
        auth=json.loads(mail["ai_metadata_json"])["manual_recipient_authorization"]
        self.assertEqual(auth["source"],"crm_user_editor")
        self.assertEqual(FIRST.approval_errors(self.conn,mail),[])
        update=self.client.patch("/api/email-outbox/"+mail["id"],json={
            "to_addr":"new.person@polymerbuyer.net",
            "cc":"team@polymerbuyer.net, iris@lanjingchemical.com",
        })
        self.assertEqual(update.status_code,200,update.text)
        after=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                     (mail["id"],)).fetchone())
        self.assertEqual(FIRST.approval_errors(self.conn,after),[])
        self.assertEqual(FIRST._manual_recipient_addresses({
            **after,"cc":"unknown-added-without-editor@polymerbuyer.net"}),set())
        self.assertTrue(any("邮箱格式无效" in x for x in FIRST.approval_errors(
            self.conn,{**after,"cc":"broken-address"})))
        # Known do-not-send addresses remain blocked despite manual selection.
        self.conn.execute("INSERT INTO contacts(id,customer_id,email,source,is_do_not_send) "
                          "VALUES('CON-BLOCK','CUS-0001','blocked@polymerbuyer.net','source',1)")
        self.conn.commit()
        blocked=self.client.patch("/api/email-outbox/"+mail["id"],json={
            "cc":"blocked@polymerbuyer.net"})
        self.assertEqual(blocked.status_code,200,blocked.text)
        latest=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                      (mail["id"],)).fetchone())
        self.assertIn("联系人已禁止发送",FIRST.approval_errors(self.conn,latest))

    def test_unverified_cold_outreach_still_requires_mx_and_first_touch_copy(self):
        cid = self.stage()
        errors = FIRST.approval_errors(self.conn, {
            "customer_id": "CUS-0001", "contact_id": cid,
            "to_addr": "buyer@example.test", "subject": "Re: Introduction",
            "body_text": "Thank you for your inquiry.",
            "in_reply_to": "<untrusted-original>"})
        self.assertIn("联系人尚未完成澜晶邮箱核验", errors)
        self.assertIn("首封正文需要明确澜晶公司身份", errors)
        self.assertNotIn("首封正文需要自然说明 China", errors)
        self.assertIn("澜晶首次开发不得引用洛可旧线程", errors)

    def test_active_wa_and_sent_evidence_block_repeat_first_touch(self):
        cid = self.verified_contact()
        self.conn.execute("INSERT INTO events(id,customer_id,channel,direction) VALUES('EVT-NEW','CUS-0001','linkedin','out')")
        self.conn.commit()
        self.assertEqual(self.generate(cid).status_code, 409)
        self.mock_provider.assert_not_called()

    def test_pending_whatsapp_blocks_parallel_first_touch(self):
        cid = self.verified_contact()
        self.conn.execute("INSERT INTO whatsapp_outbox(id,customer_id,recipient_name,phone_e164,message,send_at_beijing,content_hash) "
                          "VALUES('WAO-0001','CUS-0001','Buyer','+911234567890','Draft','2026-10-20 15:00','hash')")
        self.conn.commit()
        result = self.generate(cid)
        self.assertEqual(result.status_code, 409, result.text)
        self.mock_provider.assert_not_called()

    def test_failure_after_task_insert_rolls_back_everything(self):
        cid = self.verified_contact()
        with patch("agent_work_service._create_email_draft", return_value={"blocked": "approval_cap_reached"}):
            result = self.generate(cid)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
