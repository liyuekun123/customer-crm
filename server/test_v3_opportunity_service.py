import os
import tempfile
import unittest
from unittest import mock

import db
import opportunity_service as OS
import queries as Q
import email_reply_service as ERS
import inbound_reply_task_service as IRT
import email_ai_service as EAIS
import email_followup_service as EFS
import opportunity_handoff_service as OHS
import opportunity_task_service as OTS
import whatsapp_reply_assist_service as WRAS


class V3OpportunityTests(unittest.TestCase):
    def setUp(self):
        self.old_handoff_enabled = OHS.ENABLED
        OHS.ENABLED = True
        fd, self.path = tempfile.mkstemp(prefix="crm-v3-opportunity-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO products(code,name,category,source) VALUES('AO-1010','Antioxidant 1010','ANTIOXIDANTS','test catalog')"
        )
        self.conn.execute(
            "INSERT INTO customers(id,name,status,excluded,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("CUS-V3", "V3 Test Customer", "待背调", 0, now, now),
        )
        self.conn.commit()

    def tearDown(self):
        OHS.ENABLED = self.old_handoff_enabled
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _seed_reply_analysis(
        self,
        suffix: str,
        *,
        body: str,
        intent: str,
        products=None,
        actions=None,
        status: str = "analyzed",
        risks=None,
        confidence: float = 0.95,
        create_analysis: bool = True,
    ):
        products = products or []
        actions = actions or []
        risks = risks or []
        now = db.now_str()
        event_id = f"EVT-HO-{suffix}"
        inbound_id = f"INB-HO-{suffix}"
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,source,source_hash,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                event_id, "CUS-V3", "email", "in", "客户回复", now,
                "Re: polymer additives", body, "test", f"src-{suffix}", now,
            ),
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,
                 references_json,from_addr,to_json,cc_json,subject,body_text,
                 attachments_json,received_at_bj,kind,match_status,
                 customer_id,event_id,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                inbound_id, "INBOX", "1", suffix, f"<{suffix}@example.com>",
                "[]", "buyer@example.com", "[]", "[]", "Re: polymer additives",
                body, "[]", now, "reply", "applied", "CUS-V3", event_id, now, now,
            ),
        )
        review = IRT.ensure_reply_review_task(
            self.conn,
            "CUS-V3",
            reply_event_id=event_id,
            channel="email",
            subject="Re: polymer additives",
            body=body,
            reply_at_bj=now,
            actor="test",
        )
        analysis_id = f"AIR-HO-{suffix}"
        if create_analysis:
            self.conn.execute(
                """INSERT INTO email_reply_analysis(
                     id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,
                     status,summary,suggested_intent,requested_products_json,
                     unsupported_products_json,requested_actions_json,questions_json,
                     reply_subject,reply_body,risk_flags_json,confidence,
                     created_at,updated_at,analyzed_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    analysis_id, inbound_id, "CUS-V3", event_id, "test", "v1", f"hash-{suffix}",
                    status, body, intent, __import__("json").dumps(products),
                    "[]", __import__("json").dumps(actions), "[]",
                    "Re: polymer additives", "Thanks.", __import__("json").dumps(risks),
                    confidence, now, now, now,
                ),
            )
        self.conn.commit()
        return {
            "event_id": event_id,
            "inbound_id": inbound_id,
            "analysis_id": analysis_id,
            "task_id": review["id"],
        }

    def _seed_whatsapp_assist(
        self,
        suffix: str,
        *,
        body: str,
        status: str = "analyzed",
        risks=None,
        confidence: float = 0.90,
        create_assist: bool = True,
    ):
        risks = risks or []
        now = db.now_str()
        contact_id = f"CON-WA-{suffix}"
        event_id = f"EVT-WA-{suffix}"
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,whatsapp,phone,is_do_not_send
               ) VALUES(?,?,?,?,?,?,?)""",
            (
                contact_id, "CUS-V3", "WA Buyer", "Procurement Manager",
                "+8613000000999", "+8613000000999", 0,
            ),
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,contact_id,channel,direction,event_type,
                 occurred_at_bj,body,source,source_hash,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                event_id, "CUS-V3", contact_id, "whatsapp", "in", "客户回复",
                now, body, "test", f"src-wa-{suffix}", now,
            ),
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,timestamp_text,message_type,
                 body,match_status,customer_id,contact_id,event_id,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"WAI-{suffix}", "8613000000999", f"msg-{suffix}", "inbound",
                now, "text", body, "imported", "CUS-V3", contact_id, event_id, now, now,
            ),
        )
        review = IRT.ensure_reply_review_task(
            self.conn,
            "CUS-V3",
            reply_event_id=event_id,
            channel="whatsapp",
            body=body,
            reply_at_bj=now,
            actor="test",
        )
        if create_assist:
            self.conn.execute(
                """INSERT INTO whatsapp_reply_assist(
                     id,event_id,customer_id,contact_id,provider,prompt_version,input_hash,
                     status,summary,suggested_next_step,suggested_message,risk_flags_json,
                     confidence,provider_payload_json,created_at,updated_at,analyzed_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    f"WRA-{suffix}", event_id, "CUS-V3", contact_id, "test", "v1", f"hash-wa-{suffix}",
                    status, body, "Review and proceed safely.", "Thanks, I will check.",
                    __import__("json").dumps(risks), confidence, "{}", now, now, now,
                ),
            )
        self.conn.commit()
        return {"event_id": event_id, "task_id": review["id"], "contact_id": contact_id}

    def test_create_list_update_and_audit(self):
        opp = OS.create_opportunity(
            self.conn, "CUS-V3", product_codes=["AO-1010"], application="PP masterbatch"
        )
        self.conn.commit()
        self.assertTrue(opp["id"].startswith("OPP-"))
        self.assertEqual(opp["product_codes"], ["AO-1010"])
        self.assertEqual(len(OS.list_opportunities(self.conn, customer_id="CUS-V3")), 1)
        updated = OS.update_opportunity(
            self.conn, opp["id"], {"stage": "engaged", "next_action": "确认客户目标牌号"},
            reason="test stage move",
        )
        self.conn.commit()
        self.assertEqual(updated["stage"], "engaged")
        self.assertEqual(updated["next_action"], "确认客户目标牌号")
        changes = self.conn.execute(
            "SELECT field,new_value FROM change_log WHERE entity='sales_opportunities' AND entity_id=?",
            (opp["id"],),
        ).fetchall()
        self.assertTrue(any(r["field"] == "stage" and r["new_value"] == "engaged" for r in changes))

    def test_product_must_exist_in_crm_product_catalog(self):
        with self.assertRaises(OS.OpportunityError):
            OS.create_opportunity(self.conn, "CUS-V3", product_codes=["NOT-A-LUOKE-PRODUCT"])

    def test_da06_explicit_quote_creates_and_links_one_opportunity_idempotently(self):
        seeded = self._seed_reply_analysis(
            "QUOTE",
            body="Please quote AO-1010 CIF Busan for our current project.",
            intent="询价",
            products=["AO-1010"],
            actions=["quote"],
        )
        signal = OHS.opportunity_signal(self.conn, seeded["inbound_id"])
        self.assertEqual(signal["mode"], "create")

        out = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.conn.commit()
        self.assertTrue(out["opportunity_created"])
        self.assertTrue(out["task_linked"])
        opp = OS.get_opportunity(self.conn, out["opportunity_id"])
        self.assertEqual(opp["stage"], "qualified")
        self.assertEqual(opp["product_codes"], ["AO-1010"])
        self.assertIsNone(opp["next_action"])
        task = self.conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=?", (seeded["task_id"],)
        ).fetchone()
        self.assertEqual(task["opportunity_id"], opp["id"])

        self.conn.execute(
            """UPDATE tasks
               SET status='done',processing_state='done',done_at=?,updated_at=?
               WHERE id=?""",
            (db.now_str(), db.now_str(), seeded["task_id"]),
        )
        self.conn.commit()

        materialized = OTS.materialize_opportunity(
            self.conn, opp["id"], actor="test"
        )
        self.assertTrue(materialized["created"])
        prep = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (materialized["task_id"],)
        ).fetchone())
        self.assertEqual(prep["task_type"], "opportunity_prepare_quote_sample")
        self.assertEqual(prep["is_send"], 0)
        self.assertEqual(prep["status"], "open")

        inbound, _ = EAIS.build_context(self.conn, seeded["inbound_id"])
        calculator = {
            "ok": True,
            "source_url": "https://quote.example/api/quote-history",
            "quotes": {
                "AO-1010": {
                    "product": "AO-1010", "price": None, "currency": "USD",
                    "unit": "kg", "quote_mode": "FOB", "destination": None,
                    "history_id": None, "source": "quote_calculator",
                },
            },
            "missing_prices": ["AO-1010"],
            "mode_hint": None,
            "error": None,
        }
        with mock.patch.object(
            EAIS.QCS, "lookup_latest", return_value=calculator
        ):
            readiness = EAIS._quote_readiness(
                self.conn,
                inbound,
                {
                    "requested_products": ["AO-1010"],
                    "requested_actions": ["quote"],
                },
            )
        self.assertEqual(readiness["opportunity_id"], opp["id"])
        self.assertTrue(readiness["ready"])
        self.assertEqual(readiness["missing_prices"], ["AO-1010"])
        self.conn.commit()
        prep_after = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (prep["id"],)
        ).fetchone())
        self.assertEqual(prep_after["processing_state"], "idle")
        self.assertNotIn("【报价待补价】", prep_after["note"])
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM tasks
                   WHERE customer_id='CUS-V3' AND opportunity_id=?
                     AND task_type='opportunity_prepare_quote_sample'
                     AND status='open'""",
                (opp["id"],),
            ).fetchone()[0],
            1,
        )

        again = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.assertEqual(again["mode"], "none")
        self.assertEqual(again["reason"], "reply_task_already_linked")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM sales_opportunities WHERE customer_id='CUS-V3'"
            ).fetchone()[0],
            1,
        )

    def test_da06_explicit_quote_advances_already_linked_early_opportunity(self):
        opp = OS.create_opportunity(
            self.conn, "CUS-V3", title="Existing AO-1010 project",
            stage="engaged", product_codes=["AO-1010"], actor="test",
        )
        seeded = self._seed_reply_analysis(
            "LINKED-QUOTE",
            body="Please quote AO-1010 CIF Busan for this project.",
            intent="询价", products=["AO-1010"], actions=["quote"],
        )
        self.conn.execute(
            "UPDATE tasks SET opportunity_id=? WHERE id=?",
            (opp["id"], seeded["task_id"]),
        )
        self.conn.commit()

        signal = OHS.opportunity_signal(self.conn, seeded["inbound_id"])
        self.assertEqual(signal["mode"], "create")
        self.assertTrue(signal["linked_opportunity_upgrade"])
        self.assertEqual(signal["reuse_opportunity_id"], opp["id"])

        out = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.conn.commit()
        self.assertTrue(out["mutated"])
        self.assertTrue(out["opportunity_updated"])
        updated = OS.get_opportunity(self.conn, opp["id"])
        self.assertEqual(updated["stage"], "qualified")
        self.assertEqual(updated["product_codes"], ["AO-1010"])
        self.assertIn("Email inbound", updated["demand_summary"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM sales_opportunities WHERE customer_id='CUS-V3'"
            ).fetchone()[0],
            1,
        )

        again = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.assertEqual(again["mode"], "none")
        self.assertEqual(again["reason"], "reply_task_already_linked")
        self.assertFalse(again["mutated"])

    def test_da06_whatsapp_explicit_quote_advances_already_linked_early_opportunity(self):
        opp = OS.create_opportunity(
            self.conn, "CUS-V3", title="Existing WA AO-1010 project",
            stage="engaged", product_codes=["AO-1010"], actor="test",
        )
        seeded = self._seed_whatsapp_assist(
            "LINKED-QUOTE", body="Please quote AO-1010 FOB Qingdao.",
            status="analyzed", confidence=0.95,
        )
        self.conn.execute(
            "UPDATE tasks SET opportunity_id=? WHERE id=?",
            (opp["id"], seeded["task_id"]),
        )
        self.conn.commit()

        signal = OHS.whatsapp_opportunity_signal(self.conn, seeded["event_id"])
        self.assertEqual(signal["mode"], "create")
        self.assertTrue(signal["linked_opportunity_upgrade"])
        out = OHS.process_whatsapp_assist(self.conn, seeded["event_id"])
        self.conn.commit()
        self.assertTrue(out["mutated"])
        self.assertEqual(OS.get_opportunity(self.conn, opp["id"])["stage"], "qualified")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM sales_opportunities WHERE customer_id='CUS-V3'"
            ).fetchone()[0],
            1,
        )

    def test_da06_disabled_is_read_only_and_creates_nothing(self):
        seeded = self._seed_reply_analysis(
            "OFF",
            body="Please quote AO-1010 CIF Busan.",
            intent="询价",
            products=["AO-1010"],
            actions=["quote"],
        )
        OHS.ENABLED = False
        out = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.assertEqual(out["mode"], "none")
        self.assertEqual(out["reason"], "handoff_disabled")
        self.assertFalse(out["mutated"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sales_opportunities").fetchone()[0],
            0,
        )
        task = self.conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=?", (seeded["task_id"],)
        ).fetchone()
        self.assertIsNone(task["opportunity_id"])

    def test_da06_explicit_sample_creates_opportunity(self):
        seeded = self._seed_reply_analysis(
            "SAMPLE",
            body="We need an AO-1010 sample for evaluation.",
            intent="索样",
            products=["AO-1010"],
            actions=["sample"],
        )
        out = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.assertEqual(out["mode"], "create")
        self.assertTrue(out["opportunity_created"])
        self.assertIn("样品", OS.get_opportunity(self.conn, out["opportunity_id"])["title"])

    def test_da06_tds_request_only_suggests_and_never_creates_opportunity(self):
        seeded = self._seed_reply_analysis(
            "TDS",
            body="Please send the TDS for AO-1010.",
            intent="要资料",
            products=["AO-1010"],
            actions=["tds"],
        )
        out = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.conn.commit()
        self.assertEqual(out["mode"], "suggest")
        self.assertTrue(out["notification_id"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sales_opportunities").fetchone()[0],
            0,
        )
        task = self.conn.execute(
            "SELECT opportunity_id,note FROM tasks WHERE id=?", (seeded["task_id"],)
        ).fetchone()
        self.assertIsNone(task["opportunity_id"])
        self.assertIn("【V3商机建议】", task["note"])

    def test_da06_reuses_single_matching_active_opportunity(self):
        existing = OS.create_opportunity(
            self.conn,
            "CUS-V3",
            title="Existing AO-1010 project",
            stage="qualified",
            product_codes=["AO-1010"],
        )
        seeded = self._seed_reply_analysis(
            "REUSE",
            body="Please quote AO-1010 FOB Qingdao.",
            intent="询价",
            products=["AO-1010"],
            actions=["quote"],
        )
        out = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.assertFalse(out["opportunity_created"])
        self.assertEqual(out["opportunity_id"], existing["id"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sales_opportunities").fetchone()[0],
            1,
        )

    def test_da06_multiple_matching_opportunities_fail_closed_to_suggestion(self):
        OS.create_opportunity(
            self.conn, "CUS-V3", title="AO project A",
            stage="qualified", product_codes=["AO-1010"],
        )
        OS.create_opportunity(
            self.conn, "CUS-V3", title="AO project B",
            stage="engaged", product_codes=["AO-1010"],
        )
        seeded = self._seed_reply_analysis(
            "AMB",
            body="Please quote AO-1010 for this project.",
            intent="询价",
            products=["AO-1010"],
            actions=["quote"],
        )
        out = OHS.process_analysis(self.conn, seeded["inbound_id"])
        self.assertEqual(out["mode"], "suggest")
        self.assertEqual(out["reason"], "multiple_matching_opportunities")
        self.assertEqual(len(out["candidate_opportunity_ids"]), 2)
        task = self.conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=?", (seeded["task_id"],)
        ).fetchone()
        self.assertIsNone(task["opportunity_id"])

    def test_email_ai_analysis_invokes_da06_handoff_after_normalization(self):
        seeded = self._seed_reply_analysis(
            "HOOK",
            body="Please quote AO-1010 CIF Busan.",
            intent="询价",
            products=["AO-1010"],
            actions=["quote"],
            create_analysis=False,
        )
        original = EAIS.AIP.analyze
        EAIS.AIP.analyze = lambda context: {
            "summary": "Customer asks for AO-1010 quotation.",
            "intent": "询价",
            "requested_products": ["AO-1010"],
            "requested_actions": ["quote"],
            "questions": [],
            "suggested_next_step": "Prepare quotation after checking quantity and terms.",
            "suggested_reply_subject": "Re: polymer additives",
            "suggested_reply_body": "Thank you. I will check the quotation details.",
            "confidence": 0.95,
            "risk_flags": [],
        }
        try:
            out = EAIS.analyze_inbound(
                self.conn, seeded["inbound_id"], create_draft=False
            )
            self.conn.commit()
        finally:
            EAIS.AIP.analyze = original
        self.assertEqual(out["opportunity_handoff"]["mode"], "create")
        self.assertTrue(out["opportunity_handoff"]["opportunity_created"])
        self.assertTrue(out["opportunity_handoff"]["task_linked"])

    def test_da06_whatsapp_explicit_quote_creates_and_links_opportunity(self):
        seeded = self._seed_whatsapp_assist(
            "QUOTE",
            body="Please quote AO-1010 CIF Busan for 1 MT.",
        )
        out = OHS.process_whatsapp_assist(self.conn, seeded["event_id"])
        self.conn.commit()
        self.assertEqual(out["mode"], "create")
        self.assertTrue(out["opportunity_created"])
        self.assertTrue(out["task_linked"])
        opp = OS.get_opportunity(self.conn, out["opportunity_id"])
        self.assertEqual(opp["product_codes"], ["AO-1010"])
        self.assertEqual(opp["stage"], "qualified")
        task = self.conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=?", (seeded["task_id"],)
        ).fetchone()
        self.assertEqual(task["opportunity_id"], opp["id"])

    def test_da06_whatsapp_document_request_only_suggests(self):
        seeded = self._seed_whatsapp_assist(
            "TDS",
            body="Can you send TDS for AO-1010?",
        )
        out = OHS.process_whatsapp_assist(self.conn, seeded["event_id"])
        self.assertEqual(out["mode"], "suggest")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sales_opportunities").fetchone()[0],
            0,
        )

    def test_whatsapp_assist_invokes_da06_handoff(self):
        seeded = self._seed_whatsapp_assist(
            "HOOK",
            body="Please quote AO-1010 FOB Qingdao.",
            create_assist=False,
        )
        original = WRAS.AIP.generate_whatsapp_reply
        WRAS.AIP.generate_whatsapp_reply = lambda context: {
            "summary": "Customer requests AO-1010 quotation.",
            "suggested_next_step": "Check quotation details before reply.",
            "suggested_message": "Thanks. I will check the quotation details.",
            "confidence": 0.90,
            "risk_flags": [],
        }
        try:
            out = WRAS.analyze_event(self.conn, seeded["event_id"])
            self.conn.commit()
        finally:
            WRAS.AIP.generate_whatsapp_reply = original
        self.assertEqual(out["opportunity_handoff"]["mode"], "create")
        self.assertTrue(out["opportunity_handoff"]["opportunity_created"])
        self.assertTrue(out["opportunity_handoff"]["task_linked"])

    def test_excluded_customer_cannot_open_new_opportunity(self):
        self.conn.execute("UPDATE customers SET excluded=1 WHERE id='CUS-V3'")
        with self.assertRaises(OS.OpportunityError):
            OS.create_opportunity(self.conn, "CUS-V3", title="blocked")

    def test_lost_stage_requires_reason(self):
        opp = OS.create_opportunity(self.conn, "CUS-V3", title="Loss guard")
        with self.assertRaises(OS.OpportunityError):
            OS.update_opportunity(self.conn, opp["id"], {"stage": "lost"})
        closed = OS.update_opportunity(
            self.conn, opp["id"], {"stage": "lost", "closed_reason": "客户项目取消"}
        )
        self.assertEqual(closed["stage"], "lost")
        self.assertTrue(closed["closed_at"])

    def test_next_action_prefers_fact_gaps_then_outreach(self):
        opp = OS.create_opportunity(self.conn, "CUS-V3", title="NBA")
        a = OS.next_best_action(self.conn, opp["id"])
        self.assertEqual(a["action"], "research_company")
        self.conn.execute("UPDATE customers SET profile_md='confirmed polymer converter' WHERE id='CUS-V3'")
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,is_do_not_send) VALUES('CON-V3','CUS-V3','Buyer','buyer@example.com',0)"
        )
        OS.update_opportunity(self.conn, opp["id"], {"stage": "ready_to_contact"})
        self.conn.commit()
        b = OS.next_best_action(self.conn, opp["id"])
        self.assertEqual(b["action"], "prepare_outreach")
        self.assertFalse(b["auto_execute"])

    def test_qualified_opportunity_bypasses_pre_contact_profile_gate_for_quote_prep(self):
        opp = OS.create_opportunity(
            self.conn,
            "CUS-V3",
            title="Explicit quote request",
            stage="qualified",
            product_codes=["AO-1010"],
        )
        action = OS.next_best_action(self.conn, opp["id"])
        self.assertEqual(action["action"], "prepare_quote_sample")
        self.assertFalse(action["blocked"])

    def test_next_action_can_exclude_current_task_but_not_other_tasks(self):
        self.conn.execute(
            "UPDATE customers SET profile_md='confirmed polymer converter' WHERE id='CUS-V3'"
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,is_do_not_send) VALUES('CON-V3-X','CUS-V3','Buyer','buyer@example.com',0)"
        )
        opp = OS.create_opportunity(
            self.conn, "CUS-V3", title="Exclude current", stage="ready_to_contact"
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send
               ) VALUES(
                 'TSK-CURRENT','CUS-V3','首轮开发：准备待审批触达',
                 '2026-09-30 12:00:00','action','A','','open',?,?,1
               )""",
            (now, now),
        )
        self.conn.commit()

        normal = OS.next_best_action(self.conn, opp["id"])
        self.assertEqual(normal["action"], "execute_open_task")
        excluded = OS.next_best_action(
            self.conn, opp["id"], exclude_task_id="TSK-CURRENT"
        )
        self.assertEqual(excluded["action"], "prepare_outreach")

        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send
               ) VALUES(
                 'TSK-OTHER','CUS-V3','其他开放业务动作',
                 '2026-09-30 11:00:00','action','A','','open',?,?,0
               )""",
            (now, now),
        )
        self.conn.commit()
        blocked = OS.next_best_action(
            self.conn, opp["id"], exclude_task_id="TSK-CURRENT"
        )
        self.assertEqual(blocked["action"], "execute_open_task")
        self.assertIn("TSK-OTHER", blocked["reason"])

    def test_other_opportunity_task_does_not_block_this_opportunity(self):
        self.conn.execute(
            "UPDATE customers SET profile_md='confirmed polymer converter' WHERE id='CUS-V3'"
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,is_do_not_send) VALUES('CON-V3-MULTI','CUS-V3','Buyer','buyer2@example.com',0)"
        )
        current = OS.create_opportunity(
            self.conn, "CUS-V3", title="AO project", stage="ready_to_contact"
        )
        other = OS.create_opportunity(
            self.conn, "CUS-V3", title="UV project", stage="engaged"
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send
               ) VALUES(
                 'TSK-OTHER-OPP','CUS-V3',?,'推进另一个 UV 项目',
                 '2026-09-30 11:00:00','action','A','','open',?,?,0
               )""",
            (other["id"], now, now),
        )
        self.conn.commit()
        action = OS.next_best_action(self.conn, current["id"])
        self.assertEqual(action["action"], "prepare_outreach")

    def test_customer_opportunity_cards_include_source_nba_and_linked_tasks(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,country,website,domain,company_type,buyer_fit,
                 review_priority,review_tier,total_score,discovery_status,
                 crm_customer_id,created_at,updated_at
               ) VALUES(
                 'PRO-V3-CARD','V3 Test Customer','India','https://v3.example',
                 'v3.example','end_user','confirmed',90,'high',88,
                 'promoted_to_crm','CUS-V3',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            "UPDATE customers SET profile_md='confirmed polymer converter' WHERE id='CUS-V3'"
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,is_do_not_send) VALUES('CON-V3-CARD','CUS-V3','Buyer','card@example.com',0)"
        )
        opp = OS.create_opportunity(
            self.conn, "CUS-V3", source_candidate_id="PRO-V3-CARD",
            title="AO-1010 cable project", stage="ready_to_contact",
            product_codes=["AO-1010"], application="Cable compound",
        )
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,action,due_date,kind,priority,status,
                 created_at,updated_at,is_send
               ) VALUES(
                 'TSK-V3-CARD','CUS-V3',?,'确认 AO-1010 年用量',
                 '2026-10-03 09:00:00','action','A','open',?,?,0
               )""",
            (opp["id"], now, now),
        )
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,status,
                 created_at,updated_at,is_send
               ) VALUES(
                 'TSK-V3-UNLINKED','CUS-V3','客户级待办',
                 '2026-10-04 09:00:00','action','B','open',?,?,0
               )""",
            (now, now),
        )
        self.conn.commit()

        cards = OS.customer_opportunity_cards(self.conn, "CUS-V3")
        self.assertEqual(cards["customer_id"], "CUS-V3")
        self.assertEqual(cards["total"], 1)
        card = cards["items"][0]
        self.assertEqual(card["source_candidate"]["id"], "PRO-V3-CARD")
        self.assertEqual(card["source_candidate"]["total_score"], 88)
        self.assertEqual(card["open_task_count"], 1)
        self.assertEqual(card["open_tasks"][0]["id"], "TSK-V3-CARD")
        self.assertEqual(card["next_best_action"]["action"], "execute_open_task")
        self.assertIn("TSK-V3-CARD", card["next_best_action"]["reason"])

    def test_customer_opportunity_cards_active_only_excludes_closed(self):
        active = OS.create_opportunity(self.conn, "CUS-V3", title="Active")
        closed = OS.create_opportunity(self.conn, "CUS-V3", title="Closed")
        OS.update_opportunity(
            self.conn, closed["id"], {"stage": "lost", "closed_reason": "project stopped"}
        )
        self.conn.commit()
        cards = OS.customer_opportunity_cards(self.conn, "CUS-V3", active_only=True)
        self.assertEqual([x["id"] for x in cards["items"]], [active["id"]])
        self.assertEqual(cards["active"], 1)
        self.assertEqual(cards["closed"], 0)


    def test_stage_close_reopen_and_fresh_lost_reason_guard(self):
        opp = OS.create_opportunity(self.conn, "CUS-V3", title="Stage lifecycle", stage="qualified")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,action,due_date,kind,priority,status,created_at,updated_at,is_send)
               VALUES('TSK-STAGE-LIFE','CUS-V3',?,'Existing task','2026-10-05 10:00:00','action','A','open',?,?,0)""",
            (opp["id"], now, now),
        )
        self.conn.commit()
        with self.assertRaises(OS.OpportunityError):
            OS.update_opportunity(self.conn, opp["id"], {"stage": "lost"})
        lost = OS.update_opportunity(
            self.conn, opp["id"], {"stage": "lost", "closed_reason": "customer cancelled project"}
        )
        self.assertEqual(lost["stage"], "lost")
        self.assertTrue(lost["closed_at"])
        self.assertEqual(lost["closed_reason"], "customer cancelled project")
        reopened = OS.update_opportunity(self.conn, opp["id"], {"stage": "engaged"})
        self.assertEqual(reopened["stage"], "engaged")
        self.assertIsNone(reopened["closed_at"])
        self.assertIsNone(reopened["closed_reason"])
        with self.assertRaises(OS.OpportunityError):
            OS.update_opportunity(self.conn, opp["id"], {"stage": "lost"})
        won = OS.update_opportunity(self.conn, opp["id"], {"stage": "won"})
        self.assertEqual(won["stage"], "won")
        self.assertTrue(won["closed_at"])
        task_count = self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=?", (opp["id"],)
        ).fetchone()[0]
        self.assertEqual(task_count, 1)


    def test_workbench_adds_opportunity_context_without_changing_task_order(self):
        opp = OS.create_opportunity(
            self.conn, "CUS-V3", title="AO cable opportunity", stage="qualified",
            product_codes=["AO-1010"], application="Cable compound",
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,action,due_date,kind,priority,status,created_at,updated_at,is_send)
               VALUES('TSK-V3-WB-LINK','CUS-V3',?,'Linked opportunity task','2026-10-03 10:00:00','action','A','open',?,?,0)""",
            (opp["id"], now, now),
        )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,created_at,updated_at,is_send)
               VALUES('TSK-V3-WB-OLD','CUS-V3','Legacy unlinked task','2026-10-03 11:00:00','action','A','open',?,?,0)""",
            (now, now),
        )
        self.conn.commit()

        out = Q.workbench(self.conn, today="2026-10-02")
        rows = [x for x in out["soon"] if x["id"] in {"TSK-V3-WB-LINK", "TSK-V3-WB-OLD"}]
        self.assertEqual([x["id"] for x in rows], ["TSK-V3-WB-LINK", "TSK-V3-WB-OLD"])
        linked = rows[0]
        self.assertEqual(linked["opportunity_id"], opp["id"])
        self.assertEqual(linked["opportunity_context"]["title"], "AO cable opportunity")
        self.assertEqual(linked["opportunity_context"]["stage_label"], "需求已确认")
        self.assertEqual(linked["opportunity_context"]["product_codes"], ["AO-1010"])
        self.assertEqual(linked["opportunity_context"]["application"], "Cable compound")
        self.assertIsNone(rows[1]["opportunity_context"])


    def test_multi_opportunity_trace_keeps_threaded_email_and_outbound_tasks_separate(self):
        self.conn.execute(
            "INSERT INTO products(code,name,category,source) VALUES('UV-531','UV Absorber 531','UV ABSORBERS','test catalog')"
        )
        ao = OS.create_opportunity(
            self.conn, "CUS-V3", title="AO cable project", stage="engaged",
            product_codes=["AO-1010"], application="Cable compound",
        )
        uv = OS.create_opportunity(
            self.conn, "CUS-V3", title="UV coating project", stage="engaged",
            product_codes=["UV-531"], application="Coating",
        )
        task_created = "2026-09-30 09:00:00"
        for tid, oid, action in (
            ("TSK-TRACE-AO", ao["id"], "Follow AO cable project"),
            ("TSK-TRACE-UV", uv["id"], "Follow UV coating project"),
        ):
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,opportunity_id,action,due_date,kind,priority,status,created_at,updated_at,is_send)
                   VALUES(?,?,?,?,?,'action','A','open',?,?,1)""",
                (tid, "CUS-V3", oid, action, "2026-10-05 10:00:00", task_created, task_created),
            )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,approval_status,
                 smtp_message_id,sent_at,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,'sent','approved',?,?,?,?)""",
            ("EML-TRACE-AO", "CUS-V3", "TSK-TRACE-AO", "buyer@example.com", "AO project", "AO follow-up",
             "<ao-sent@example.com>", "2026-09-30 10:00:00", task_created, task_created),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,approval_status,
                 smtp_message_id,sent_at,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,'sent','approved',?,?,?,?)""",
            ("EML-TRACE-UV", "CUS-V3", "TSK-TRACE-UV", "buyer@example.com", "UV project", "UV follow-up",
             "<uv-sent@example.com>", "2026-09-30 10:05:00", task_created, task_created),
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,task_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,'auto_send','sent','approved',?,?,?)""",
            ("WAO-TRACE-AO", "CUS-V3", "TSK-TRACE-AO", "Buyer", "+15550000001", "AO WA", "2026-09-30 11:00",
             "trace-ao", task_created, task_created),
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,task_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,'auto_send','sent','approved',?,?,?)""",
            ("WAO-TRACE-UV", "CUS-V3", "TSK-TRACE-UV", "Buyer", "+15550000001", "UV WA", "2026-09-30 11:05",
             "trace-uv", task_created, task_created),
        )
        self.conn.commit()

        email_trace = {
            r["id"]: r["opportunity_id"] for r in self.conn.execute(
                """SELECT e.id,t.opportunity_id FROM email_outbox e
                   JOIN tasks t ON t.id=e.task_id WHERE e.id LIKE 'EML-TRACE-%'"""
            )
        }
        wa_trace = {
            r["id"]: r["opportunity_id"] for r in self.conn.execute(
                """SELECT w.id,t.opportunity_id FROM whatsapp_outbox w
                   JOIN tasks t ON t.id=w.task_id WHERE w.id LIKE 'WAO-TRACE-%'"""
            )
        }
        self.assertEqual(email_trace, {"EML-TRACE-AO": ao["id"], "EML-TRACE-UV": uv["id"]})
        self.assertEqual(wa_trace, {"WAO-TRACE-AO": ao["id"], "WAO-TRACE-UV": uv["id"]})

        ao_reply = ERS.ingest_reply(self.conn, {
            "folder": "INBOX", "imap_uidvalidity": "1", "uid": "trace-ao-1",
            "message_id": "<ao-reply-1@example.com>", "in_reply_to": "<ao-sent@example.com>",
            "from_addr": "buyer@example.com", "to": ["sales@example.com"], "cc": [],
            "subject": "Re: AO project", "body_text": "Please quote AO-1010",
            "received_at_bj": "2026-10-01 10:00:00", "kind": "reply",
            "references": [], "attachments": [],
        })
        uv_reply = ERS.ingest_reply(self.conn, {
            "folder": "INBOX", "imap_uidvalidity": "1", "uid": "trace-uv-1",
            "message_id": "<uv-reply-1@example.com>", "in_reply_to": "<uv-sent@example.com>",
            "from_addr": "buyer@example.com", "to": ["sales@example.com"], "cc": [],
            "subject": "Re: UV project", "body_text": "Please send UV-531 TDS",
            "received_at_bj": "2026-10-01 11:00:00", "kind": "reply",
            "references": [], "attachments": [],
        })
        self.assertEqual(ao_reply["opportunity_id"], ao["id"])
        self.assertEqual(uv_reply["opportunity_id"], uv["id"])
        review_rows = [dict(r) for r in self.conn.execute(
            """SELECT id,opportunity_id,event_id,status FROM tasks
               WHERE customer_id='CUS-V3' AND task_type='reply_review' ORDER BY opportunity_id"""
        )]
        self.assertEqual(len(review_rows), 2)
        reviews = {r["opportunity_id"]: r for r in review_rows}
        self.assertEqual(reviews[ao["id"]]["event_id"], ao_reply["event_id"])
        self.assertEqual(reviews[uv["id"]]["event_id"], uv_reply["event_id"])

        ao_reply_2 = ERS.ingest_reply(self.conn, {
            "folder": "INBOX", "imap_uidvalidity": "1", "uid": "trace-ao-2",
            "message_id": "<ao-reply-2@example.com>", "in_reply_to": "<ao-sent@example.com>",
            "from_addr": "buyer@example.com", "to": ["sales@example.com"], "cc": [],
            "subject": "Re: AO project", "body_text": "AO-1010 annual volume is 10 MT",
            "received_at_bj": "2026-10-01 12:00:00", "kind": "reply",
            "references": [], "attachments": [],
        })
        self.assertEqual(ao_reply_2["reply_task_id"], reviews[ao["id"]]["id"])
        self.assertEqual(
            self.conn.execute("SELECT event_id FROM tasks WHERE id=?", (reviews[uv["id"]]["id"],)).fetchone()["event_id"],
            uv_reply["event_id"],
        )

        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
               VALUES('EVT-TRACE-AO-OUT','CUS-V3','email','out','跟进','2026-10-01 13:00:00','AO answer','test','trace-ao-out',?)""",
            (db.now_str(),),
        )
        closed = IRT.close_reply_review_tasks_after_outbound(
            self.conn, "CUS-V3", outbound_event_id="EVT-TRACE-AO-OUT",
            outbound_at_bj="2026-10-01 13:00:00", opportunity_id=ao["id"],
        )
        self.assertEqual(closed["closed"], [reviews[ao["id"]]["id"]])
        self.assertEqual(
            self.conn.execute("SELECT status FROM tasks WHERE id=?", (reviews[uv["id"]]["id"],)).fetchone()["status"],
            "open",
        )

        quote_columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(quotes)")}
        wa_inbound_columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(whatsapp_inbound)")}
        self.assertIn("opportunity_id", quote_columns)
        self.assertNotIn("task_id", quote_columns)
        self.assertNotIn("opportunity_id", wa_inbound_columns)
        self.assertNotIn("task_id", wa_inbound_columns)


    def test_opportunity_scoped_ai_context_excludes_other_project_quotes_and_newer_reply(self):
        self.conn.execute(
            "INSERT INTO products(code,name,category,source) VALUES('UV-531','UV Absorber 531','UV ABSORBERS','test catalog')"
        )
        ao = OS.create_opportunity(
            self.conn, "CUS-V3", title="AI AO project", product_codes=["AO-1010"], application="Cable",
        )
        uv = OS.create_opportunity(
            self.conn, "CUS-V3", title="AI UV project", product_codes=["UV-531"], application="Coating",
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,action,kind,status,created_at,updated_at,is_send)
               VALUES('TSK-AI-AO','CUS-V3',?,'Follow AO project','follow_up','open',?,?,0)""",
            (ao["id"], now, now),
        )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,action,kind,status,created_at,updated_at,is_send)
               VALUES('TSK-AI-UV','CUS-V3',?,'Follow UV project','follow_up','open',?,?,0)""",
            (uv["id"], now, now),
        )
        self.conn.execute(
            "INSERT INTO quotes(id,customer_id,opportunity_id,product_code,price,currency,created_at) VALUES('Q-AI-AO','CUS-V3',?,'AO-1010',2.8,'USD',?)",
            (ao["id"], now),
        )
        self.conn.execute(
            "INSERT INTO quotes(id,customer_id,opportunity_id,product_code,price,currency,created_at) VALUES('Q-AI-UV','CUS-V3',?,'UV-531',7.0,'USD',?)",
            (uv["id"], now),
        )
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
               VALUES('EVT-AI-AO','CUS-V3','email','in','客户回复','2026-10-01 10:00:00','Re: AO','Need AO quote','test','ai-ao',?)""",
            (now,),
        )
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
               VALUES('EVT-AI-UV','CUS-V3','email','in','客户回复','2026-10-01 11:00:00','Re: UV','Need UV TDS','test','ai-uv',?)""",
            (now,),
        )
        for iid, uid, mid, task_id, event_id, subject, body, received in (
            ('INB-AI-AO','901','<ai-ao@example.com>','TSK-AI-AO','EVT-AI-AO','Re: AO','Need AO quote','2026-10-01 10:00:00'),
            ('INB-AI-UV','902','<ai-uv@example.com>','TSK-AI-UV','EVT-AI-UV','Re: UV','Need UV TDS','2026-10-01 11:00:00'),
        ):
            self.conn.execute(
                """INSERT INTO email_inbound(
                     id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,references_json,
                     from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                     kind,match_status,customer_id,task_id,event_id,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (iid,'INBOX','1',uid,mid,mid,'[]','buyer@example.com','[]','[]',subject,body,'[]',received,
                 'reply','applied','CUS-V3',task_id,event_id,now,now),
            )
        self.conn.commit()

        state = EAIS._business_state(self.conn, "CUS-V3", ao["id"])
        self.assertEqual([x["id"] for x in state["recent_quotes"]], ["Q-AI-AO"])
        self.assertEqual([x["id"] for x in state["open_tasks"]], ["TSK-AI-AO"])
        memory = EFS._followup_memory(
            self.conn,
            {"id": "TSK-AI-AO", "customer_id": "CUS-V3", "opportunity_id": ao["id"], "action": "Follow AO project"},
            history=[], focus_products=["AO-1010"],
        )
        self.assertEqual([x["product_code"] for x in memory["product_evidence"]["quoted_products"]], ["AO-1010"])
        self.assertEqual(memory["current_purpose"]["opportunity_id"], ao["id"])

        inbound, context = EAIS.build_context(self.conn, "INB-AI-AO")
        self.assertEqual(inbound["id"], "INB-AI-AO")
        self.assertEqual(context["inbound"]["opportunity_id"], ao["id"])
        self.assertEqual([x["product_code"] for x in context["business_state"]["recent_quotes"]], ["AO-1010"])
        self.assertEqual([x["id"] for x in context["business_state"]["open_tasks"]], ["TSK-AI-AO"])


    def test_manual_reply_review_reassignment_controls_email_ai_context_and_draft_task_link(self):
        self.conn.execute(
            "INSERT INTO products(code,name,category,source) VALUES('UV-531','UV Absorber 531','UV ABSORBERS','test catalog')"
        )
        ao = OS.create_opportunity(self.conn, "CUS-V3", title="Original AO thread", product_codes=["AO-1010"])
        uv = OS.create_opportunity(self.conn, "CUS-V3", title="Manually reassigned UV project", product_codes=["UV-531"])
        now = db.now_str()
        task_created = "2026-09-30 09:00:00"
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,action,kind,status,created_at,updated_at,is_send)
               VALUES('TSK-MANUAL-THREAD','CUS-V3',?,'Original AO outbound','follow_up','done',?,?,1)""",
            (ao["id"], task_created, task_created),
        )
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
               VALUES('EVT-MANUAL-REPLY','CUS-V3','email','in','客户回复','2026-10-01 09:00:00','Re: project','Please send the relevant TDS','test','manual-reply',?)""",
            (now,),
        )
        review = IRT.ensure_reply_review_task(
            self.conn, "CUS-V3", reply_event_id="EVT-MANUAL-REPLY", channel="email",
            subject="Re: project", body="Please send the relevant TDS",
            reply_at_bj="2026-10-01 09:00:00", opportunity_id=ao["id"],
        )
        self.assertTrue(review["created"])
        self.conn.execute(
            "UPDATE tasks SET opportunity_id=?,updated_at=? WHERE id=?",
            (uv["id"], now, review["id"]),
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,references_json,
                 from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                 kind,match_status,customer_id,task_id,event_id,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ('INB-MANUAL-REPLY','INBOX','1','950','<manual-reply@example.com>','<manual-reply@example.com>','[]',
             'buyer@example.com','[]','[]','Re: project','Please send the relevant TDS','[]','2026-10-01 09:00:00',
             'reply','applied','CUS-V3','TSK-MANUAL-THREAD','EVT-MANUAL-REPLY',now,now),
        )
        self.conn.commit()

        inbound, context = EAIS.build_context(self.conn, "INB-MANUAL-REPLY")
        self.assertEqual(context["inbound"]["opportunity_id"], uv["id"])
        draft_id = EAIS._create_reply_draft(
            self.conn, inbound,
            {"risk_flags": [], "reply_subject": "Re: project", "reply_body": "Please find the confirmed TDS attached."},
            enforce_approval_budget=False,
        )
        self.assertTrue(draft_id)
        outbox = self.conn.execute("SELECT task_id,status,approval_status FROM email_outbox WHERE id=?", (draft_id,)).fetchone()
        self.assertEqual(outbox["task_id"], review["id"])
        self.assertIn(outbox["status"], {"draft", "awaiting_approval"})
        self.assertEqual(outbox["approval_status"], "awaiting_approval")
        self.assertEqual(
            self.conn.execute("SELECT opportunity_id FROM tasks WHERE id=?", (outbox["task_id"],)).fetchone()["opportunity_id"],
            uv["id"],
        )



if __name__ == "__main__":
    unittest.main()
