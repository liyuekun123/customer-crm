import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import email_ai_provider as AIP
import email_followup_service as EFS
import router_email as RE


class EmailFollowupSubjectTests(unittest.TestCase):
    def test_only_correctable_copy_flags_are_eligible_and_repair_is_bounded(self):
        task={"task_type":"no_reply_followup"}
        base={"status":"needs_review","outbox_id":None,
              "risk_flags":["repeated_product_list_in_followup"],"provider_payload":{}}
        r=EFS._followup_copy_repair(base,task)
        self.assertEqual(r["attempt"],1)
        self.assertIn("Do not repeat",r["objective"])
        import ai_writing_input_projection as INPUT
        self.assertEqual(INPUT.merge_legacy({"commercial_context_hash":"fixture"},{"followup_copy_repair":r},lane="followup")["followup_copy_repair"],r)
        for attempt in (1,2):
            nxt=EFS._followup_copy_repair({**base,"provider_payload":{"_followup_copy_repair":{"attempt":attempt}}},task)
            self.assertEqual(nxt["attempt"],attempt+1)
        self.assertIsNone(EFS._followup_copy_repair({**base,"provider_payload":{"_followup_copy_repair":{"attempt":3}}},task))
        self.assertIsNone(EFS._followup_copy_repair({**base,"risk_flags":[*base["risk_flags"],"contact_not_verified"]},task))
        self.assertIsNone(EFS._followup_copy_repair({**base,"provider_payload":{"followup_decision":"defer"}},task))
        self.assertIsNone(EFS._followup_copy_repair({**base,"outbox_id":"EML-existing"},task))
        self.assertIsNone(EFS._followup_copy_repair(base,{"task_type":"opportunity_follow_quote_sample"}))

    def test_revoked_draft_is_not_reused_and_all_guards_are_rechecked(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        conn.execute.return_value.fetchone.side_effect = [
            {'id': 'TSK-FAKE', 'customer_id': 'CUS-FAKE', 'status': 'open'},
            {'id': 'CUS-FAKE', 'name': 'Example Corp'},
            {'status': 'cancelled', 'approval_status': 'revoked'},
            {'id': 'GEN-FAKE', 'status': 'blocked', 'outbox_id': None},
        ]
        old = {'id': 'GEN-FAKE', 'status': 'generated', 'outbox_id': 'EML-OLD'}
        with patch.object(EFS, '_existing_generation', return_value=old), \
             patch.object(EFS, '_block_reason', return_value=('task_not_due', None, None)) as guard, \
             patch.object(EFS, '_upsert_state', return_value='GEN-FAKE') as upsert:
            result = EFS.generate_for_task(conn, 'TSK-FAKE')
        self.assertEqual(guard.call_args.kwargs['ignore_outbox_id'], None)
        self.assertEqual(upsert.call_args.kwargs['outbox_id'], None)
        self.assertFalse(result['reused'])
        self.assertEqual(result['status'], 'blocked')

    def test_active_approved_draft_is_not_detached(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        conn.execute.return_value.fetchone.side_effect = [
            {'id': 'TSK-FAKE', 'customer_id': 'CUS-FAKE', 'status': 'open'},
            {'id': 'CUS-FAKE', 'name': 'Example Corp'},
            {'status': 'scheduled', 'approval_status': 'approved'},
            {'id': 'GEN-FAKE', 'status': 'blocked', 'outbox_id': 'EML-ACTIVE'},
        ]
        old = {'id': 'GEN-FAKE', 'status': 'generated', 'outbox_id': 'EML-ACTIVE'}
        with patch.object(EFS, '_existing_generation', return_value=old), \
             patch.object(EFS, '_block_reason', return_value=('task_not_due', None, None)), \
             patch.object(EFS, '_upsert_state', return_value='GEN-FAKE') as upsert:
            EFS.generate_for_task(conn, 'TSK-FAKE')
        self.assertEqual(upsert.call_args.kwargs['outbox_id'], 'EML-ACTIVE')

    def _raw(self):
        return {
            "suggested_subject": "Polymer additives for your masterbatch business",
            "suggested_body": "We supply polymer additives from China.",
            "focus_products": [],
            "risk_flags": [],
        }

    def test_first_outreach_does_not_gain_reply_prefix(self):
        result = EFS._normalize(self._raw(), {"allowed_products": [], "latest_outbound": None})
        self.assertEqual(result["subject"], "Polymer additives for your masterbatch business")

    def test_followup_with_prior_outbound_gains_reply_prefix(self):
        result = EFS._normalize(self._raw(), {"allowed_products": [], "latest_outbound": {"subject": "Earlier"}})
        self.assertEqual(result["subject"], "Re: Polymer additives for your masterbatch business")

    def test_sender_identity_normalizes_ascii_apostrophe_to_alex_li(self):
        raw = self._raw()
        raw["suggested_body"] = "I'm Iris from Qingdao Luoke Chemical in China. We supply polymer additives."
        result = EFS._normalize(raw, {"allowed_products": [], "latest_outbound": None})
        self.assertIn("I'm Alex Li from Qingdao Luoke Chemical", result["body"])
        self.assertNotIn("I'm Iris", result["body"])
        self.assertEqual(result["body"].count("Alex Li | Qingdao Luoke Chemical Co., Ltd."), 1)

    def test_sender_identity_normalizes_curly_apostrophe_to_alex_li(self):
        raw = self._raw()
        raw["suggested_body"] = "I’m Iris from Qingdao Luoke Chemical, a source from China."
        result = EFS._normalize(raw, {"allowed_products": [], "latest_outbound": None})
        self.assertIn("I'm Alex Li from Qingdao Luoke Chemical", result["body"])
        self.assertNotIn("I’m Iris", result["body"])
        self.assertEqual(result["body"].count("Alex Li | Qingdao Luoke Chemical Co., Ltd."), 1)

    def test_existing_alex_li_identity_keeps_single_signature(self):
        raw = self._raw()
        raw["suggested_body"] = "I'm Alex Li from Qingdao Luoke Chemical in China."
        result = EFS._normalize(raw, {"allowed_products": [], "latest_outbound": None})
        self.assertIn("I'm Alex Li from Qingdao Luoke Chemical", result["body"])
        self.assertEqual(result["body"].count("Alex Li | Qingdao Luoke Chemical Co., Ltd."), 1)

    def test_mechanical_copy_of_latest_outbound_is_blocked_for_review(self):
        previous = (
            "Dear Team,\n\nDoes your team currently source antioxidants or UV stabilizers "
            "for plastics customers? Qingdao Luoke Chemical in China supplies these "
            "additives and can share specifications if relevant.\n\nBest regards,\nAlex Li"
        )
        raw = self._raw()
        raw["suggested_body"] = previous
        result = EFS._normalize(raw, {
            "allowed_products": [],
            "latest_outbound": {"subject": "Earlier", "body": previous},
            "task": {"action": "若无回复，仅做一次简短转介确认"},
        })
        self.assertIn(
            "followup_too_similar_to_latest_outbound",
            result["risk_flags"],
        )

    def test_substantive_multi_grade_followup_is_not_blocked_by_legacy_count_gate(self):
        raw = self._raw()
        raw["suggested_body"] = (
            "Dear Team,\n\nAlongside AO-1010 and AO-168, Qingdao Lanjing Chemical "
            "supplies the AO-B215 blend (AO-168/AO-1010 2:1), AO-1076 and UV-531 "
            "in low-dust granule form. Would TDS/COA on any of these grades help?\n\nBest regards,\nAlex Li"
        )
        products = [
            {"code": "AO-1010", "aliases": []},
            {"code": "AO-168", "aliases": []},
            {"code": "AO-B215", "aliases": []},
            {"code": "AO-1076", "aliases": []},
            {"code": "UV-531", "aliases": []},
        ]
        result = EFS._normalize(raw, {
            "allowed_products": products,
            "luoke_business_context": {"product_policy": {"sellable_product_catalog": products}},
            "latest_outbound": {"subject": "Earlier", "body": "Different prior email from China."},
            "task": {"action": "如无回复，仅做一次简短转介确认，不重复产品列表"},
        })
        self.assertNotIn("repeated_product_list_in_followup", result["risk_flags"])
        self.assertEqual(result["risk_flags"], [])

    def test_inflight_task_guard_prevents_concurrent_duplicate_generation(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        with EFS._claim_inflight_task("TSK-RACE-1") as first_acquired:
            self.assertTrue(first_acquired)
            second = EFS.generate_for_task(conn, "TSK-RACE-1")
            self.assertEqual(second["status"], "blocked")
            self.assertEqual(second["block_reason"], "generation_in_flight")
            self.assertFalse(second["created_draft"])
            conn.execute.assert_not_called()
    def test_bounce_recovery_to_new_contact_does_not_use_reply_prefix(self):
        raw = self._raw()
        raw["suggested_subject"] = "Re: Polymer additives"
        result = EFS._normalize(raw, {
            "allowed_products": [],
            "latest_outbound": {"subject": "Earlier", "body": "Earlier message from China."},
            "task": {"action": "退信恢复: 通过 email 向已核验备用联系人发送简短转介"},
        })
        self.assertEqual(result["subject"], "Polymer additives")

    def test_exact_product_code_recovery_from_outbound_text(self):
        allowed = [
            {"code": "AO-1010"},
            {"code": "AO-168"},
            {"code": "AO-1680"},
            {"code": "UV-531"},
        ]
        found = EFS._exact_product_codes_in_text(
            "China supply option for AO-1010 and AO-168; no UV item discussed.",
            allowed,
        )
        self.assertEqual(found, ["AO-1010", "AO-168"])
        self.assertNotIn("AO-1680", found)
        self.assertNotIn("UV-531", found)

    def test_focus_products_recovers_codes_from_legacy_outbound_without_related_products(self):
        fd, path = tempfile.mkstemp(prefix="followup-focus-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-01 10:00:00"
            for code in ("AO-1010", "AO-168", "AO-1680"):
                conn.execute(
                    "INSERT INTO products(code,name,category,source) VALUES(?,?,?,?)",
                    (code, code, "ANTIOXIDANTS", "test"),
                )
            conn.execute(
                """INSERT INTO customers(id,name,status,created_at,updated_at)
                   VALUES('CUS-FOCUS','Focus Customer','已发邮件',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO events(
                     id,customer_id,direction,channel,event_type,occurred_at_bj,
                     subject,body,related_products,created_at
                   ) VALUES(
                     'EVT-FOCUS','CUS-FOCUS','out','email','首轮开发','2026-09-28 15:00:00',
                     'China supply option for AO-1010 and AO-168',
                     'We can support AO-1010 and AO-168 from China.',NULL,?
                   )""",
                (now,),
            )
            conn.commit()
            allowed = EFS.EAIS._allowed_products(conn)
            history = EFS.EAIS._recent_history(conn, "CUS-FOCUS", None)
            focus = EFS._focus_products(
                conn,
                {"id": "TSK-FOCUS", "customer_id": "CUS-FOCUS", "action": "Follow up", "note": ""},
                history,
                allowed,
            )
            self.assertEqual(focus, ["AO-1010", "AO-168"])
            self.assertNotIn("AO-1680", focus)
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)

    def test_legacy_followup_uses_linked_real_email_event_before_ambiguous_prose(self):
        fd, path = tempfile.mkstemp(prefix="followup-channel-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-01 10:00:00"
            conn.execute(
                """INSERT INTO customers(id,name,status,created_at,updated_at)
                   VALUES('CUS-CH','Legacy Channel Co','已发邮件',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO contacts(id,customer_id,name,email,is_primary,is_do_not_send,verify_result)
                   VALUES('CON-CH','CUS-CH','Buyer','buyer@example.com',1,0,'通过')"""
            )
            conn.execute(
                """INSERT INTO events(
                     id,customer_id,channel,direction,event_type,occurred_at_bj,created_at
                   ) VALUES('EVT-CH','CUS-CH','email','out','跟进','2026-09-25 10:00:00',?)""",
                (now,),
            )
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,event_id,action,note,due_date,kind,status,is_send,
                     processing_state,created_at,updated_at
                   ) VALUES(
                     'TSK-CH','CUS-CH','EVT-CH','若无回复则继续联系人核验',
                     '不要跨渠道重复 WhatsApp；此前真实发送为 Email',
                     '2026-09-30 10:00:00','follow_up','open',1,'idle',?,?
                   )""",
                (now, now),
            )
            conn.commit()
            task = dict(conn.execute("SELECT * FROM tasks WHERE id='TSK-CH'").fetchone())
            customer = dict(conn.execute("SELECT * FROM customers WHERE id='CUS-CH'").fetchone())
            self.assertEqual(EFS._authoritative_legacy_channel(conn, task), "email")
            blocker, anchor, contact = EFS._block_reason(
                conn, task, customer,
                now=__import__("datetime").datetime(2026, 10, 1, 12, 0, 0),
            )
            self.assertIsNone(blocker)
            self.assertIsNotNone(anchor)
            self.assertEqual(contact["id"], "CON-CH")
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)

    def test_same_contact_linked_followup_creates_real_thread_and_visible_quote(self):
        fd, path = tempfile.mkstemp(prefix="followup-thread-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-01 10:00:00"
            conn.execute(
                """INSERT INTO customers(id,name,status,country,created_at,updated_at)
                   VALUES('CUS-THREAD','Thread Co','已发邮件','Italy',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO contacts(id,customer_id,name,email,is_primary,is_do_not_send,verify_result)
                   VALUES('CON-THREAD','CUS-THREAD','Buyer','buyer@example.com',1,0,'通过')"""
            )
            conn.execute(
                """INSERT INTO events(
                     id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,
                     subject,body,message_id,created_at
                   ) VALUES(
                     'EVT-THREAD','CUS-THREAD','CON-THREAD','email','out','跟进',
                     '2026-09-23 15:00:00','Original subject','Original sent body',
                     '<thread-parent@example.com>',?
                   )""",
                (now,),
            )
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,event_id,action,due_date,kind,status,is_send,
                     processing_state,inferred_task_type,created_at,updated_at
                   ) VALUES(
                     'TSK-THREAD','CUS-THREAD','EVT-THREAD','若无回复请转采购负责人',
                     '2026-09-30 15:00:00','follow_up','open',1,'idle','no_reply_followup',?,?
                   )""",
                (now, now),
            )
            task = dict(conn.execute("SELECT * FROM tasks WHERE id='TSK-THREAD'").fetchone())
            contact = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-THREAD'").fetchone())
            normalized = {
                "subject": "Re: Original subject",
                "body": "Dear Buyer,\n\nCould you please forward my previous email to purchasing?",
            }
            email_id = EFS._create_draft(conn, task, contact, normalized)
            row = dict(conn.execute("SELECT * FROM email_outbox WHERE id=?", (email_id,)).fetchone())
            self.assertEqual(row["in_reply_to"], "<thread-parent@example.com>")
            self.assertEqual(json.loads(row["references_json"]), ["<thread-parent@example.com>"])
            self.assertIn("Original Message", row["body_text"])
            self.assertIn("Original sent body", row["body_text"])
            self.assertIn("<blockquote", row["body_html"])
            self.assertEqual(row["status"], "awaiting_approval")
            self.assertEqual(row["approval_status"], "awaiting_approval")
            self.assertIsNone(row["ai_provider"])
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)

    def test_followup_draft_persists_provider_and_skill_audit_metadata(self):
        fd, path = tempfile.mkstemp(prefix="followup-ai-meta-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-05 09:00:00"
            conn.execute(
                """INSERT INTO customers(id,name,status,country,created_at,updated_at)
                   VALUES('CUS-AIM','AI Meta Co','已发邮件','Italy',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO contacts(id,customer_id,name,email,is_primary,is_do_not_send,verify_result)
                   VALUES('CON-AIM','CUS-AIM','Buyer','buyer@example.com',1,0,'通过')"""
            )
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,status,is_send,task_type,
                     processing_state,created_at,updated_at
                   ) VALUES(
                     'TSK-AIM','CUS-AIM','第7-10天跟进','2026-10-05 09:00',
                     'follow_up','open',1,'no_reply_followup','idle',?,?
                   )""",
                (now, now),
            )
            conn.commit()
            task = dict(conn.execute("SELECT * FROM tasks WHERE id='TSK-AIM'").fetchone())
            contact = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-AIM'").fetchone())
            provider_meta = {
                "audit_id": "PCA-TEST",
                "skill_routing": ["luoke-crm-maintain", "foreign-trade expert"],
                "skills_loaded": ["luoke-crm-maintain", "foreign-trade expert"],
            }
            email_id = EFS._create_draft(
                conn, task, contact,
                {"subject": "Re: Follow-up", "body": "Dear Buyer,\n\nA concise follow-up from China."},
                provider_meta=provider_meta,
                ai_context_hash="ctx-hash-123",
            )
            row = dict(conn.execute("SELECT * FROM email_outbox WHERE id=?", (email_id,)).fetchone())
            self.assertEqual(row["ai_provider"], AIP.MODE)
            self.assertEqual(row["ai_model"], AIP.current_model())
            self.assertEqual(row["ai_prompt_version"], AIP.FOLLOWUP_PROMPT_VERSION)
            self.assertEqual(row["ai_context_hash"], "ctx-hash-123")
            meta = json.loads(row["ai_metadata_json"])
            self.assertEqual(meta["provider_audit"]["audit_id"], "PCA-TEST")
            self.assertEqual(meta["provider_audit"]["skills_loaded"][0], "luoke-crm-maintain")
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)

    def test_no_reply_without_event_falls_back_to_latest_sent_same_recipient_thread(self):
        fd, path = tempfile.mkstemp(prefix="followup-thread-fallback-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-05 08:00:00"
            conn.execute(
                """INSERT INTO customers(id,name,status,country,created_at,updated_at)
                   VALUES('CUS-TF','Thread Fallback Co','已发邮件','韩国',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO contacts(
                     id,customer_id,name,email,is_primary,is_do_not_send,verify_result
                   ) VALUES(
                     'CON-TF','CUS-TF','Team','team@example.com',1,0,'通过'
                   )"""
            )
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,contact_id,to_addr,subject,body_text,body_html,
                     status,approval_status,content_hash,smtp_message_id,sent_at,
                     references_json,created_at,updated_at
                   ) VALUES(
                     'EML-TF-PARENT','CUS-TF','CON-TF','team@example.com',
                     'Original additives email','Original sent content',NULL,
                     'sent','approved','parent-hash','<tf-parent@example.com>',
                     '2026-10-01 09:00:00','[]',?,?
                   )""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,status,is_send,
                     task_type,inferred_task_type,processing_state,created_at,updated_at
                   ) VALUES(
                     'TSK-TF','CUS-TF','第7-10天跟进','2026-10-05 08:00',
                     'follow_up','open',1,'no_reply_followup','no_reply_followup',
                     'idle',?,?
                   )""",
                (now, now),
            )
            conn.commit()
            task = dict(conn.execute("SELECT * FROM tasks WHERE id='TSK-TF'").fetchone())
            contact = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-TF'").fetchone())
            parent = EFS._linked_outbound_thread_parent(conn, task, contact)
            self.assertIsNotNone(parent)
            self.assertEqual(parent["message_id"], "<tf-parent@example.com>")
            email_id = EFS._create_draft(
                conn,
                task,
                contact,
                {
                    "subject": "Re: Original additives email",
                    "body": "Dear Team,\n\nJust following up on my previous note.",
                },
            )
            draft = dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id=?", (email_id,)
            ).fetchone())
            self.assertEqual(draft["in_reply_to"], "<tf-parent@example.com>")
            self.assertIn("<tf-parent@example.com>", json.loads(draft["references_json"]))
            self.assertIn("Original Message", draft["body_text"])
            self.assertIn("Original sent content", draft["body_text"])
            self.assertIn("<blockquote", draft["body_html"])

            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,status,is_send,
                     task_type,inferred_task_type,processing_state,created_at,updated_at
                   ) VALUES(
                     'TSK-TF-OPP','CUS-TF','商机无回复跟进','2026-10-05 08:00',
                     'follow_up','open',1,'opportunity_contact_followup','opportunity_stage',
                     'idle',?,?
                   )""",
                (now, now),
            )
            conn.commit()
            opp_task = dict(conn.execute(
                "SELECT * FROM tasks WHERE id='TSK-TF-OPP'"
            ).fetchone())
            opp_parent = EFS._linked_outbound_thread_parent(conn, opp_task, contact)
            self.assertIsNotNone(opp_parent)
            self.assertEqual(opp_parent["message_id"], "<tf-parent@example.com>")
            opp_email_id = EFS._create_draft(
                conn, opp_task, contact,
                {
                    "subject": "Re: Original additives email",
                    "body": "Dear Team,\n\nHow do our quoted prices compare with your targets?",
                },
            )
            opp_draft = dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id=?", (opp_email_id,)
            ).fetchone())
            self.assertEqual(opp_draft["in_reply_to"], "<tf-parent@example.com>")
            self.assertIn("<tf-parent@example.com>", json.loads(opp_draft["references_json"]))
            self.assertIn("Original sent content", opp_draft["body_text"])
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)

    def test_approval_preflight_repairs_legacy_followup_missing_parent_quote_and_revokes_approval(self):
        fd, path = tempfile.mkstemp(prefix="followup-thread-repair-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-05 08:00:00"
            conn.execute(
                """INSERT INTO customers(id,name,status,country,created_at,updated_at)
                   VALUES('CUS-TR','Thread Repair Co','已发邮件','韩国',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO contacts(
                     id,customer_id,name,email,is_primary,is_do_not_send,verify_result
                   ) VALUES(
                     'CON-TR','CUS-TR','Team','team@example.com',1,0,'通过'
                   )"""
            )
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,contact_id,to_addr,subject,body_text,status,
                     approval_status,content_hash,smtp_message_id,sent_at,
                     references_json,created_at,updated_at
                   ) VALUES(
                     'EML-TR-PARENT','CUS-TR','CON-TR','team@example.com',
                     'Original additives email','Original parent content',
                     'sent','approved','parent-hash','<tr-parent@example.com>',
                     '2026-10-01 09:00:00','[]',?,?
                   )""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,status,is_send,
                     task_type,inferred_task_type,processing_state,created_at,updated_at
                   ) VALUES(
                     'TSK-TR','CUS-TR','第3-5天跟进','2026-10-05 08:00',
                     'follow_up','open',1,'no_reply_followup','no_reply_followup',
                     'idle',?,?
                   )""",
                (now, now),
            )
            bad = {
                "id": "EML-TR-BAD",
                "customer_id": "CUS-TR",
                "contact_id": "CON-TR",
                "task_id": "TSK-TR",
                "to_addr": "team@example.com",
                "cc": None,
                "subject": "Re: Follow-up on additives",
                "body_text": "Dear Team,\n\nJust following up on my previous note.",
                "body_html": "<div>Dear Team,<br><br>Just following up on my previous note.</div>",
                "attachments_json": "[]",
                "send_at_beijing": "2026-10-05 10:00",
                "send_at_utc": None,
                "in_reply_to": None,
                "references_json": "[]",
                "status": "approved",
                "approval_status": "approved",
                "approved_content_hash": "old-approved-hash",
                "approved_at": now,
                "approved_by": "user",
                "content_hash": "old-content-hash",
                "created_at": now,
                "updated_at": now,
            }
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,contact_id,task_id,to_addr,cc,subject,body_text,body_html,
                     attachments_json,send_at_beijing,send_at_utc,in_reply_to,references_json,
                     status,approval_status,approved_content_hash,approved_at,approved_by,
                     content_hash,created_at,updated_at
                   ) VALUES(
                     :id,:customer_id,:contact_id,:task_id,:to_addr,:cc,:subject,:body_text,:body_html,
                     :attachments_json,:send_at_beijing,:send_at_utc,:in_reply_to,:references_json,
                     :status,:approval_status,:approved_content_hash,:approved_at,:approved_by,
                     :content_hash,:created_at,:updated_at
                   )""",
                bad,
            )
            conn.commit()
            row = dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-TR-BAD'"
            ).fetchone())
            with self.assertRaises(RE.HTTPException) as ctx:
                RE._ensure_followup_thread_integrity(conn, row)
            self.assertEqual(ctx.exception.status_code, 409)
            repaired = dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-TR-BAD'"
            ).fetchone())
            self.assertEqual(repaired["status"], "awaiting_approval")
            self.assertEqual(repaired["approval_status"], "awaiting_approval")
            self.assertIsNone(repaired["approved_content_hash"])
            self.assertEqual(repaired["in_reply_to"], "<tr-parent@example.com>")
            self.assertIn("<tr-parent@example.com>", json.loads(repaired["references_json"]))
            self.assertIn("Original Message", repaired["body_text"])
            self.assertIn("Original parent content", repaired["body_text"])
            self.assertTrue(RE.ERB.has_visible_reply_quote(
                repaired["body_text"], repaired["body_html"]
            ))
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)

    def test_different_contact_never_inherits_linked_outbound_thread(self):
        fd, path = tempfile.mkstemp(prefix="followup-thread-contact-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-01 10:00:00"
            conn.execute(
                """INSERT INTO customers(id,name,status,created_at,updated_at)
                   VALUES('CUS-THREAD2','Thread Co 2','已发邮件',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO contacts(id,customer_id,email,is_primary)
                   VALUES('CON-OLD','CUS-THREAD2','old@example.com',1)"""
            )
            conn.execute(
                """INSERT INTO contacts(id,customer_id,email,is_primary)
                   VALUES('CON-NEW','CUS-THREAD2','new@example.com',0)"""
            )
            conn.execute(
                """INSERT INTO events(
                     id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,
                     subject,body,message_id,created_at
                   ) VALUES(
                     'EVT-THREAD2','CUS-THREAD2','CON-OLD','email','out','跟进',
                     '2026-09-23 15:00:00','Original subject','Original sent body',
                     '<thread-parent2@example.com>',?
                   )""",
                (now,),
            )
            task = {
                "id": "TSK-THREAD2", "customer_id": "CUS-THREAD2", "event_id": "EVT-THREAD2",
                "action": "退信恢复: 联系备用联系人", "task_type": "no_reply_followup",
            }
            new_contact = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-NEW'").fetchone())
            self.assertIsNone(EFS._linked_outbound_thread_parent(conn, task, new_contact))
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)

    def test_followup_block_reason_respects_low_frequency_lifecycle(self):
        fd, path = tempfile.mkstemp(prefix="followup-life-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-01 10:00:00"
            conn.execute(
                """INSERT INTO customers(
                     id,name,status,created_at,updated_at
                   ) VALUES(
                     'CUS-FUP-LIFE','Lifecycle Followup','已发邮件',?,?
                   )""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,status,created_at,updated_at,
                     task_type,processing_state,is_send
                   ) VALUES(
                     'TSK-FUP-LIFE','CUS-FUP-LIFE','Email 跟进',
                     '2026-09-30 16:00:00','follow_up','open',?,?,
                     'no_reply_followup','idle',1
                   )""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,status,created_at,updated_at,
                     task_type,processing_state,is_send
                   ) VALUES(
                     'TSK-FUP-LF','CUS-FUP-LIFE','低频复核',
                     '2099-01-01 10:00:00','waiting','open',?,?,
                     'low_frequency_review','idle',0
                   )""",
                (now, now),
            )
            conn.commit()
            task = dict(conn.execute(
                "SELECT * FROM tasks WHERE id='TSK-FUP-LIFE'"
            ).fetchone())
            customer = dict(conn.execute(
                "SELECT * FROM customers WHERE id='CUS-FUP-LIFE'"
            ).fetchone())

            blocker, anchor, contact = EFS._block_reason(
                conn,
                task,
                customer,
                now=__import__("datetime").datetime(2026, 10, 1, 18, 0, 0),
            )
            self.assertEqual(
                blocker, "lifecycle_low_frequency_requires_review"
            )
            self.assertIsNone(anchor)
            self.assertIsNone(contact)
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)

    def test_followup_v2_memory_structures_real_conversation_facts(self):
        fd, path = tempfile.mkstemp(prefix="followup-v2-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-09-30 10:00:00"
            conn.execute(
                """INSERT INTO customers(id,name,status,created_at,updated_at)
                   VALUES('CUS-FUP-V2','Memory Polymer','已发邮件',?,?)""",
                (now, now),
            )
            events = [
                (
                    "EVT-FUP-1","out","email","开发邮件","2026-09-01 10:00:00",
                    "Polymer additives",
                    "首封介绍抗氧剂并询问采购负责人。",
                    "Dear Team, do you source antioxidants for your polymer business?",
                    json.dumps(["AO-1010"], ensure_ascii=False),
                ),
                (
                    "EVT-FUP-2","in","email","客户回复","2026-09-03 11:00:00",
                    "Re: Polymer additives",
                    "客户要求联系采购同事。",
                    "Please contact our purchasing colleague.",
                    json.dumps(["AO-1010"], ensure_ascii=False),
                ),
                (
                    "EVT-FUP-3","out","email","跟进邮件","2026-09-10 10:00:00",
                    "Re: Polymer additives",
                    "已向采购同事做一次短转介。",
                    "Could you please confirm whether AO-168 is relevant to your current sourcing?",
                    json.dumps(["AO-168"], ensure_ascii=False),
                ),
            ]
            for row in events:
                conn.execute(
                    """INSERT INTO events(
                         id,customer_id,direction,channel,event_type,occurred_at_bj,
                         subject,summary,body,related_products,created_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (row[0], "CUS-FUP-V2", *row[1:], now),
                )
            conn.execute(
                """INSERT INTO quotes(
                     id,customer_id,event_id,product_code,product_name,price,currency,
                     unit,valid_until,created_at
                   ) VALUES(
                     'Q-FUP-1','CUS-FUP-V2','EVT-FUP-3','AO-168','Antioxidant 168',
                     3.05,'USD','kg','2026-10-15','2026-09-10 10:05:00'
                   )"""
            )
            conn.commit()

            history = EFS.EAIS._recent_history(conn, "CUS-FUP-V2", None)
            task = {
                "id": "TSK-FUP-V2",
                "customer_id": "CUS-FUP-V2",
                "action": "若无回复，仅做一次简短转介确认，不重复产品列表",
                "note": "当前目的：确认采购联系人，不重新介绍完整产品线。",
                "kind": "follow_up",
                "due_date": "2026-09-30 16:00:00",
            }
            memory = EFS._followup_memory(
                conn,
                task,
                history=history,
                focus_products=["AO-168"],
            )

            self.assertEqual(
                AIP.FOLLOWUP_PROMPT_VERSION,
                "customer-followup-v5-commercial-intent-decision",
            )
            self.assertEqual(memory["first_outbound"]["id"], "EVT-FUP-1")
            self.assertEqual(
                [x["event_id"] for x in memory["customer_replies"]],
                ["EVT-FUP-2"],
            )
            self.assertEqual(memory["previous_attempts"]["count"], 2)
            self.assertEqual(
                [x["event_id"] for x in memory["previous_attempts"]["items"]],
                ["EVT-FUP-1", "EVT-FUP-3"],
            )
            questions = [
                q
                for item in memory["asked_topics"]
                for q in item["questions"]
            ]
            self.assertTrue(any("source antioxidants" in q for q in questions))
            self.assertTrue(any("AO-168" in q for q in questions))
            self.assertEqual(
                memory["current_purpose"]["action"],
                task["action"],
            )
            self.assertEqual(
                memory["product_evidence"]["focus_products"],
                ["AO-168"],
            )
            self.assertTrue(any(
                x["product_code"] == "AO-168"
                for x in memory["product_evidence"]["quoted_products"]
            ))
            self.assertTrue(any(
                "AO-1010" in x["products"]
                for x in memory["product_evidence"]["event_products"]
            ))
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)
    def test_manual_time_override_reapproved_can_dispatch_before_source_task_due(self):
        fd, path = tempfile.mkstemp(prefix="followup-time-override-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        conn = db.get_conn(path)
        try:
            db.init_db(conn)
            now = "2026-10-06 09:04:15"
            conn.execute(
                """INSERT INTO customers(id,name,status,created_at,updated_at)
                   VALUES('CUS-OVR','Override Co','已发邮件',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,status,kind,is_send,created_at,updated_at
                   ) VALUES(
                     'TSK-OVR','CUS-OVR','若无回复则跟进','2026-10-06 10:00',
                     'open','follow_up',1,?,?
                   )""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,task_id,status,approval_status,send_at_beijing,
                     content_hash,approved_content_hash,approved_at,approved_by,created_at,updated_at
                   ) VALUES(
                     'EML-OVR','CUS-OVR','TSK-OVR','approved','approved','2026-10-06 09:05',
                     'hash-1','hash-1','2026-10-06 09:04:15','user',?,?
                   )""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO email_followup_generation(
                     id,task_id,customer_id,provider,prompt_version,input_hash,status,outbox_id,created_at,updated_at
                   ) VALUES(
                     'FUP-OVR','TSK-OVR','CUS-OVR','test','v1','input','generated','EML-OVR',?,?
                   )""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
                   VALUES('email_outbox','EML-OVR','send_at_beijing','2026-10-06 10:00',
                          '2026-10-06 09:05','web','人工重新设定时间','2026-10-06 09:04:07')"""
            )
            conn.commit()

            with patch.object(EFS, "_block_reason", return_value=("task_not_due", None, None)):
                self.assertEqual(EFS.pre_send_followup_errors(conn, "EML-OVR", action="schedule"), [])
                self.assertEqual(EFS.pre_send_followup_errors(conn, "EML-OVR", action="send_now_expired"), [])
                conn.execute("DELETE FROM change_log WHERE entity_id='EML-OVR'")
                self.assertEqual(
                    EFS.pre_send_followup_errors(conn, "EML-OVR", action="send_now_expired"),
                    ["半自动跟进发送前复核未通过：task_not_due"],
                )
        finally:
            conn.close()
            if os.path.exists(path):
                os.unlink(path)


if __name__ == "__main__":
    unittest.main()
