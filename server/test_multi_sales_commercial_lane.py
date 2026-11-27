"""M6-13 owner-bound followup shadow plan and personal signature draft tests.

Test-only fake sales B/C and fake customers; no external provider requests.
"""
import os
import unittest
from unittest.mock import patch
from datetime import datetime

import multi_sales_commercial_lane as LANE
import multi_sales_mailbox as MAIL
import multi_sales_signature_settings as SIGN
import multi_sales_email_policy as POLICY
import multi_sales_trial_readiness as READINESS
import email_followup_service as EFS
import worker_orchestrator_service as WORKER
from test_multi_sales_api_scope import SalesScopeTests


class PersonalCommercialLaneTests(SalesScopeTests):
    def setUp(self):
        super().setUp()
        for ident in ("b","c"):
            self.c.execute("UPDATE channel_accounts SET enabled=1,verification_status='verified'"
                           " WHERE id=?",("mail_"+ident,))
            self.c.execute(
                """INSERT INTO user_channel_bindings(
                   user_id,account_id,permission,is_default,active)
                   VALUES(?,?,'owner',1,1)""",
                ("usr_"+ident,"mail_"+ident))
            self.c.execute(
                """INSERT INTO crm_user_preferences(user_id,default_email_account_id)
                   VALUES(?,?)""",("usr_"+ident,"mail_"+ident))
            self.c.execute(
                """INSERT INTO mailbox_transport_profiles(mailbox_account_id,status,
                      transport_key,provider_type)
                   VALUES(?,'ready',?,'email_mcp')""",
                ("mail_"+ident,"http://127.0.0.1:" + ("4193" if ident=="b" else "4194")))
            SIGN.save(self.c,"usr_"+ident,"mail_"+ident,
                signature_text=("Best regards,\nFake "+ident.upper()
                               +"\n"+ident+"@lanjing.test"),show_logo=False)
            self.c.execute(
                """INSERT INTO tasks(id,customer_id,status,task_type,
                                      assigned_user_id,due_date,next_worker_at)
                   VALUES(?,?,'open','no_reply_followup',?,'2026-10-28 09:00',
                          '2026-10-28 09:00')""",
                ("FOLLOW-"+ident,"C-"+ident,"usr_"+ident))
        self.c.commit()

    def test_distinct_owners_have_independent_ready_mailboxes_and_no_mutation(self):
        unchanged=self.c.total_changes
        b=LANE.preflight(self.c,"FOLLOW-b",as_of="2026-10-29 14:00")
        c=LANE.preflight(self.c,"FOLLOW-c",as_of="2026-10-29 14:00")
        self.assertEqual(b["state"],LANE.READY)
        self.assertEqual(c["state"],LANE.READY)
        self.assertEqual((b["sales_owner_user_id"],b["mailbox_account_id"]),
                         ("usr_b","mail_b"))
        self.assertEqual((c["sales_owner_user_id"],c["mailbox_account_id"]),
                         ("usr_c","mail_c"))
        self.assertEqual(b["sender_display_name"],"Fake b")
        self.assertEqual(c["sender_display_name"],"Fake c")
        self.assertEqual(unchanged,self.c.total_changes)
        plan=LANE.shadow_plan(self.c,as_of="2026-10-29 14:00")
        self.assertEqual(plan["ready"],2)
        self.assertEqual(plan["drafts_created"],0)
        self.assertEqual(plan["messages_sent"],0)
        self.assertEqual(unchanged,self.c.total_changes)

    def test_owner_handoff_and_original_sender_mismatch_are_held(self):
        self.c.execute("UPDATE customers SET owner_user_id='usr_c' WHERE id='C-b'")
        self.assertEqual(LANE.preflight(self.c,"FOLLOW-b",
                         as_of="2026-10-29 14:00")["reason"],
                         "task_assignee_differs_from_customer_owner")
        self.c.execute("UPDATE customers SET owner_user_id='usr_b' WHERE id='C-b'")
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,status,approval_status,
                   sales_owner_user_id,mailbox_account_id)
               VALUES('SENT-OTHER','C-b','sent','approved','usr_alex','mail_alex_lanjing')""")
        self.assertEqual(LANE.preflight(self.c,"FOLLOW-b",
                          as_of="2026-10-29 14:00")["reason"],
                          "existing_thread_sender_mismatch_requires_handoff")

    def test_inactive_missing_signature_disabled_account_and_early_due_block(self):
        self.assertEqual(LANE.preflight(self.c,"FOLLOW-b",
                         as_of="2026-10-27 14:00")["reason"],"not_due")
        self.c.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_b'")
        self.assertEqual(LANE.preflight(self.c,"FOLLOW-b",
                          as_of="2026-10-29 14:00")["reason"],
                          "original_mailbox_outbound_not_verified")
        self.c.execute("UPDATE channel_accounts SET enabled=1 WHERE id='mail_b'")
        self.c.execute("DELETE FROM email_account_signatures WHERE account_id='mail_b'")
        self.assertEqual(LANE.preflight(self.c,"FOLLOW-b",
                          as_of="2026-10-29 14:00")["reason"],
                          "personal_signature_missing")
        self.c.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_b'")
        self.assertEqual(LANE.preflight(self.c,"FOLLOW-b",
                          as_of="2026-10-29 14:00")["reason"],"employee_not_active")

    def test_new_draft_personal_signature_freezes_owner_and_account(self):
        normalized={"subject":"Fake follow up","body":"Would you have feedback?",
                    "risk_flags":[],"focus_products":[]}
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}), \
             patch.object(EFS.EAS,"auto_select",return_value={"requested":False}), \
             patch.object(EFS.ABS,"require_slot",return_value={"allowed":True}), \
             patch.object(EFS.SV,"send_plan",return_value={"email_bj":"2026-10-30 14:00"}), \
             patch.object(EFS,"_linked_outbound_thread_parent",return_value=None):
            email_id=EFS._create_draft(
                self.c,dict(self.c.execute("SELECT * FROM tasks WHERE id='FOLLOW-b'").fetchone()),
                dict(self.c.execute("SELECT * FROM contacts WHERE id='CON-b'").fetchone()),
                normalized)
            result=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                       (email_id,)).fetchone())
            self.assertEqual(result["sales_owner_user_id"],"usr_b")
            self.assertEqual(result["mailbox_account_id"],"mail_b")
            self.assertIn("Fake B",result["body_text"])
            self.assertNotIn("Alex Li",result["body_text"])
            self.assertFalse(POLICY.approval_identity_errors(self.c,result))
            self.assertEqual(result["approval_status"],"awaiting_approval")
            self.assertIsNone(result["approved_at"])
            self.assertIsNone(result["email_mcp_msgid"])

    def test_main_generator_blocks_wrong_sender_before_any_provider(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}), \
             patch.object(EFS.AIP,"generate_followup",
                          side_effect=AssertionError("Provider must not run")):
            self.c.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_b'")
            with self.assertRaises(LANE.PersonalLaneHold):
                EFS.generate_for_task(self.c,"FOLLOW-b")
            self.assertEqual(self.c.execute(
                "SELECT COUNT(*) FROM email_followup_generation WHERE task_id='FOLLOW-b'"
            ).fetchone()[0],0)

    def test_ai_prompt_uses_private_sales_identity_and_never_company_alex_phone(self):
        capture={}
        def fake_provider(context):
            capture.update(context)
            return {"suggested_subject":"Fake Follow-up",
                    "suggested_body":"We source polymer additives from China and welcome feedback.",
                    "summary":"Fake summary","focus_products":[],"risk_flags":[]}
        fake_contact=dict(self.c.execute(
            "SELECT * FROM contacts WHERE id='CON-b'").fetchone())
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}), \
             patch.object(EFS,"_block_reason",
                 return_value=(None,"2026-10-01 10:00:00",fake_contact)), \
             patch.object(EFS.EAIS,"_allowed_products",return_value=[]), \
             patch.object(EFS.EAIS,"_recent_history",return_value=[]), \
             patch.object(EFS,"_latest_outbound",return_value=None), \
             patch.object(EFS,"_focus_products",return_value=[]), \
             patch.object(EFS,"_followup_memory",return_value={}), \
             patch.object(EFS.AIP,"generate_followup",side_effect=fake_provider):
            result=EFS.generate_for_task(self.c,"FOLLOW-b",create_draft=False)
        self.assertEqual(capture["personal_sender"]["email"],"b@lanjing.test")
        self.assertEqual(capture["luoke_business_context"]["company"]["sender_name"],"Fake b")
        self.assertEqual(capture["luoke_business_context"]["company"]["sender_tel"],"")
        self.assertFalse(any("Alex Li (" in rule and "sender identity" in rule
                             for rule in capture["constraints"]["rules"]))
        self.assertEqual(result.get("outbox_id"),None)

    def test_trial_readiness_separates_login_draft_and_real_sender_activation(self):
        before=self.c.total_changes
        report=READINESS.assess(self.c)
        self.assertEqual(report["employee_accounts"],2)
        self.assertEqual(report["login_preflight_candidates"],2)
        self.assertEqual(report["personal_draft_preflight_candidates"],2)
        self.assertFalse(report["can_enable_global_multiuser_now"])
        self.assertEqual(self.c.total_changes,before)
        self.c.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_c'")
        gated=READINESS.assess(self.c)
        self.assertEqual(gated["login_preflight_candidates"],2)
        self.assertEqual(gated["personal_draft_preflight_candidates"],1)
        self.assertEqual(gated["mailbox_sending_trial_status"],
                         "blocked_pending_independent_MCP_and_E2E")

    def test_worker_returns_per_owner_shadow_plan_without_provider_or_drafts(self):
        def get_connection():
            import sqlite3
            conn=sqlite3.connect(self.dbpath)
            conn.row_factory=sqlite3.Row
            return conn
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}), \
             patch.object(WORKER,"get_conn",side_effect=get_connection), \
             patch.object(WORKER.TASK_WORK_SYNC,"run_once",
                          side_effect=AssertionError("No personal worker execution")):
            out=WORKER._step_general_task_worker(10)
        self.assertTrue(out["commercial_mutations_blocked"])
        self.assertEqual(out["personal_followup_preflight"]["ready"],2)
        self.assertEqual(out["personal_followup_preflight"]["drafts_created"],0)


if __name__=="__main__":
    unittest.main()
