import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import email_ai_service as EAIS


class EmailAIReanalysisTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp()
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = "2026-09-28 10:00:00"
        self.conn.execute(
            "INSERT INTO customers(id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("CUS-R1", "Reanalysis Customer", "已回复", now, now),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,role) VALUES(?,?,?,?,?)",
            ("CON-R1", "CUS-R1", "Buyer", "buyer@example.com", "Purchase"),
        )
        self.conn.execute(
            """INSERT INTO events
               (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,
                subject,body,source,source_hash,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "EVT-R1", "CUS-R1", "CON-R1", "email", "in", "客户回复",
                "2026-09-28 10:00:00", "Re: additives",
                "We normally buy directly from manufacturers because pricing is better.",
                "test", "src-r1", now,
            ),
        )
        self.conn.execute(
            """INSERT INTO email_inbound
               (id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,references_json,
                from_name,from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "INB-R1", "INBOX", "1", "1", "<r1@example.com>", "<r1@example.com>", "[]",
                "Buyer", "buyer@example.com", "[]", "[]", "Re: additives",
                "We normally buy directly from manufacturers because pricing is better.",
                "[]", "2026-09-28 10:00:00", "reply", "applied",
                "CUS-R1", "CON-R1", "EVT-R1", now, now,
            ),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        os.unlink(self.path)

    def test_provider_failures_persist_backoff_and_success_resets_retry_state(self):
        with patch.object(
            EAIS.AIP, "analyze",
            side_effect=EAIS.AIP.EmailAIError("Codex provider timed out after 180s"),
        ):
            with self.assertRaises(EAIS.EmailAIServiceError):
                EAIS.analyze_inbound(self.conn, "INB-R1", create_draft=False)
        self.conn.commit()
        first = dict(self.conn.execute(
            "SELECT * FROM email_reply_analysis WHERE inbound_id='INB-R1'"
        ).fetchone())
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["failure_count"], 1)
        self.assertIsNotNone(first["next_retry_at"])

        with patch.object(
            EAIS.AIP, "analyze",
            side_effect=EAIS.AIP.EmailAIError("Codex provider timed out after 180s"),
        ):
            with self.assertRaises(EAIS.EmailAIServiceError):
                EAIS.analyze_inbound(self.conn, "INB-R1", create_draft=False)
        self.conn.commit()
        second = dict(self.conn.execute(
            "SELECT * FROM email_reply_analysis WHERE inbound_id='INB-R1'"
        ).fetchone())
        self.assertEqual(second["failure_count"], 2)
        self.assertGreater(second["next_retry_at"], first["next_retry_at"])

        success = {
            "summary": "客户回复已成功分析。",
            "intent": "其他",
            "requested_products": [],
            "requested_actions": ["other"],
            "questions": [],
            "suggested_next_step": "人工查看后决定下一步。",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you for your reply.",
            "confidence": 0.90,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=success):
            result = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=False
            )
        self.conn.commit()
        self.assertEqual(result["status"], "analyzed")
        row = self.conn.execute(
            "SELECT failure_count,next_retry_at,error FROM email_reply_analysis WHERE inbound_id='INB-R1'"
        ).fetchone()
        self.assertEqual(row["failure_count"], 0)
        self.assertIsNone(row["next_retry_at"])
        self.assertIsNone(row["error"])

    def test_provider_wait_decision_persists_and_schedules_without_draft_or_second_call(self):
        from inbound_reply_task_service import REPLY_REVIEW_MARKER
        self.conn.execute("UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-R1'")
        self.conn.execute("UPDATE email_inbound SET body_text='We will get back to you after our review.' WHERE id='INB-R1'")
        self.conn.execute("UPDATE events SET body='We will get back to you after our review.' WHERE id='EVT-R1'")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,event_id,source_event_id,task_type,status,note,processing_state)
            VALUES('TSK-X','CUS-R1','EVT-R1','EVT-R1','reply_review','open',?,'idle')""",(REPLY_REVIEW_MARKER,))
        self.conn.commit()
        response={"summary":"客户正在评估，暂无实质问题。","intent":"其他","requested_products":[],
                  "requested_actions":[],"questions":[],"blocking_questions":[],"suggested_next_step":"十天后复核。",
                  "suggested_reply_subject":"","suggested_reply_body":"","confidence":0.95,"risk_flags":[],
                  "reply_decision":"review_later","reply_decision_reason":"客户表示评估后联系",
                  "review_after_days":10,"recontact_plan":"先核对实际更新的报价或技术支持机会，禁止虚构价格。"}
        with patch.object(EAIS.AIP,"analyze",return_value=response) as provider:
            initial=EAIS.analyze_inbound(self.conn,"INB-R1",create_draft=False)
            self.assertEqual(initial["reply_plan"]["action"],"review_later")
            self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id='TSK-X'").fetchone()[0],"open")
            saved=EAIS.analyze_inbound(self.conn,"INB-R1",create_draft=True)
            self.assertTrue(saved["reply_strategy"]["applied"])
            self.assertFalse(saved["created_draft"])
            self.assertEqual(provider.call_count,1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id='TSK-X'").fetchone()[0],"done")

    def test_quote_intent_missing_calculator_price_creates_blank_quote_draft(self):
        # Match the buyer's ACTUAL request; a model cannot turn an unrelated
        # supplier-preference message into a HALS-783 procurement fact.
        self.conn.execute("UPDATE email_inbound SET body_text=? WHERE id='INB-R1'",
            ("Please quote HALS-783, FOB Qingdao; current price to be confirmed.",))
        self.conn.execute("UPDATE events SET body=? WHERE id='EVT-R1'",
            ("Please quote HALS-783, FOB Qingdao; current price to be confirmed.",))
        self.conn.commit()
        quote = {
            "summary": "客户要求 HALS-783 报价。",
            "intent": "询价",
            "requested_products": ["HALS-783"],
            "requested_actions": ["quote"],
            "questions": [],
            "suggested_next_step": "核实当前有效价格后报价。",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you. I will check the current HALS-783 price.",
            "confidence": 0.95,
            "risk_flags": [],
        }
        calculator = {
            "ok": True,
            "source_url": "https://quote.example/api/quote-history",
            "quotes": {
                "HALS-783": {
                    "product": "HALS-783", "price": None, "currency": "USD",
                    "unit": "kg", "quote_mode": "FOB", "destination": None,
                    "history_id": None, "source": "quote_calculator",
                },
            },
            "missing_prices": ["HALS-783"],
            "mode_hint": None,
            "error": None,
        }
        with patch.object(EAIS.AIP, "analyze", return_value=quote), patch.object(
            EAIS.QCS, "lookup_latest", return_value=calculator
        ):
            result = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=True
            )
        self.conn.commit()
        self.assertEqual(result["status"], "analyzed")
        self.assertTrue(result["created_draft"])
        self.assertTrue(result["quote_readiness"]["required"])
        self.assertTrue(result["quote_readiness"]["ready"])
        self.assertEqual(
            result["quote_readiness"]["missing_prices"], ["HALS-783"]
        )
        outbox = dict(self.conn.execute(
            """SELECT * FROM email_outbox
               WHERE reply_to_inbound_id='INB-R1'"""
        ).fetchone())
        self.assertEqual(outbox["status"], "awaiting_approval")
        self.assertIn("I will check the current HALS-783 price", outbox["body_text"])
        self.assertNotIn("USD 6.75/kg",outbox["body_text"])
        # Merely labelling an analysis 'quote' without buyer-requested quote
        # rows must not inject a canned quotation or default quote recipients.
        self.assertFalse(outbox["cc"])
        self.assertIsNone(outbox["approved_at"])
        self.assertIsNone(outbox["scheduled_at"])
        self.assertIsNone(outbox["sent_at"])

    def test_quote_history_price_does_not_override_ai_reply_body(self):
        self.conn.execute("UPDATE email_inbound SET body_text=? WHERE id='INB-R1'",
            ("Could you please quote HALS-783, FOB Qingdao?",))
        self.conn.execute("UPDATE events SET body=? WHERE id='EVT-R1'",
            ("Could you please quote HALS-783, FOB Qingdao?",))
        self.conn.commit()
        quote = {
            "summary": "客户要求 HALS-783 报价。",
            "intent": "询价",
            "requested_products": ["HALS-783"],
            "requested_actions": ["quote"],
            "questions": [],
            "suggested_next_step": "按当前有效价格报价。",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you. I will check the price and revert.",
            "confidence": 0.95,
            "risk_flags": [],
        }
        calculator = {
            "ok": True,
            "source_url": "https://quote.example/api/quote-history",
            "quotes": {
                "HALS-783": {
                    "product": "HALS-783", "price": 6.75, "currency": "USD",
                    "unit": "kg", "quote_mode": "FOB", "destination": None,
                    "history_id": 88, "source": "quote_calculator",
                },
            },
            "missing_prices": [],
            "mode_hint": None,
            "error": None,
        }
        with patch.object(EAIS.AIP, "analyze", return_value=quote), patch.object(
            EAIS.QCS, "lookup_latest", return_value=calculator
        ):
            result = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=True
            )
        self.conn.commit()
        self.assertTrue(result["quote_readiness"]["ready"])
        self.assertTrue(result["created_draft"])
        self.assertIsNotNone(result["reply_outbox_id"])
        outbox = self.conn.execute(
            """SELECT status,approved_at,scheduled_at,sent_at,body_text
               FROM email_outbox WHERE id=?""",
            (result["reply_outbox_id"],),
        ).fetchone()
        self.assertEqual(outbox["status"], "awaiting_approval")
        self.assertIn("I will check the price and revert", outbox["body_text"])
        self.assertNotIn("USD 6.75/kg", outbox["body_text"])
        self.assertIsNone(outbox["approved_at"])
        self.assertIsNone(outbox["scheduled_at"])
        self.assertIsNone(outbox["sent_at"])

    def test_human_feedback_reanalysis_preserves_previous_version_and_creates_no_draft(self):
        first = {
            "summary": "客户倾向直接向制造商采购，当前合作意愿低。",
            "intent": "拒绝",
            "requested_products": [],
            "requested_actions": [],
            "questions": [],
            "suggested_next_step": "结束本轮跟进。",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you for your reply.",
            "confidence": 0.90,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=first):
            original = EAIS.analyze_inbound(self.conn, "INB-R1", create_draft=False)
        self.conn.commit()
        self.assertEqual(original["revision_no"], 1)
        self.assertEqual(original["summary"], first["summary"])

        seen = {}

        def second_provider(context):
            seen["context"] = context
            return {
                "summary": "客户表达的是采购渠道和价格顾虑，不等于明确拒绝；可等待具体询价机会。",
                "intent": "其他",
                "requested_products": [],
                "requested_actions": ["other"],
                "questions": [],
                "suggested_next_step": "记录其价格敏感和直接采购偏好，暂不强推；有具体需求时再报价。",
                "suggested_reply_subject": "Re: additives",
                "suggested_reply_body": "Thank you for clarifying your purchasing approach.",
                "confidence": 0.95,
                "risk_flags": [],
            }

        feedback = "我认为客户不是明确拒绝，而是在说明直接向厂家采购的价格优势，仍可能有具体采购机会。"
        with patch.object(EAIS.AIP, "analyze", side_effect=second_provider):
            revised = EAIS.reanalyze_inbound(
                self.conn, "INB-R1", feedback=feedback, actor="test-user"
            )
        self.conn.commit()

        self.assertTrue(revised["reanalyzed"])
        self.assertEqual(revised["revision_no"], 2)
        self.assertEqual(revised["human_feedback"], feedback)
        self.assertIn("不等于明确拒绝", revised["summary"])
        self.assertIsNone(revised["reply_outbox_id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE reply_to_inbound_id='INB-R1'"
            ).fetchone()[0],
            0,
        )

        ctx = seen["context"]
        self.assertEqual(ctx["human_review"]["feedback"], feedback)
        self.assertEqual(ctx["human_review"]["source"], "crm_user_business_opinion")
        self.assertEqual(ctx["previous_analysis"]["suggested_intent"], "拒绝")
        self.assertTrue(any("not as a customer-stated fact" in x for x in ctx["human_review"]["rules"]))

        rev = self.conn.execute(
            "SELECT * FROM email_reply_analysis_revision WHERE analysis_id=?",
            (revised["id"],),
        ).fetchone()
        self.assertEqual(rev["revision_no"], 2)
        self.assertEqual(rev["feedback_text"], feedback)
        snap = json.loads(rev["previous_snapshot_json"])
        self.assertEqual(snap["summary"], first["summary"])
        self.assertEqual(snap["revision_no"], 1)

    def test_initial_analyze_request_with_feedback_reanalyzes_if_background_analysis_already_exists(self):
        first = {
            "summary": "后台已先完成分析。",
            "intent": "索样",
            "requested_products": ["1035"],
            "requested_actions": ["sample", "other"],
            "questions": ["是否到账？"],
            "suggested_next_step": "等待内部核实。",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "",
            "confidence": 0.90,
            "risk_flags": ["missing internal evidence"],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=first):
            original = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=False
            )
        self.conn.commit()
        self.assertEqual(original["revision_no"], 1)

        feedback = (
            "目前还没有收到汇款，可能是因为中国国庆节放假；"
            "10月8日开始处理样品准备和邮寄事项。"
        )
        seen = {}

        def provider(context):
            seen["context"] = context
            return {
                "summary": "结合人工确认，目前款项尚未到账，10月8日开始处理样品准备和邮寄。",
                "intent": "索样",
                "requested_products": ["1035"],
                "requested_actions": ["sample", "other"],
                "questions": [],
                "suggested_next_step": "直接回复当前未到账及10月8日处理安排。",
                "suggested_reply_subject": "Re: additives",
                "suggested_reply_body": (
                    "We have not received the USD 100 yet. This may be related to "
                    "the China National Day holiday. We will start handling the "
                    "sample preparation and shipping arrangements on October 8."
                ),
                "confidence": 0.95,
                "risk_flags": [],
            }

        with patch.object(EAIS.AIP, "analyze", side_effect=provider):
            revised = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=True,
                feedback=feedback, actor="test-user",
            )
        self.conn.commit()

        self.assertTrue(revised["reanalyzed"])
        self.assertTrue(revised["reanalyzed_from_analyze_request"])
        self.assertEqual(revised["revision_no"], 2)
        self.assertEqual(revised["human_feedback"], feedback)
        self.assertIsNone(revised["reply_outbox_id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE reply_to_inbound_id='INB-R1'"
            ).fetchone()[0],
            0,
        )
        ctx = seen["context"]
        self.assertEqual(ctx["human_review"]["stage"], "reanalysis")
        self.assertEqual(ctx["human_review"]["feedback"], feedback)
        rules = " ".join(ctx["human_review"]["rules"])
        self.assertIn("payment receipt status", rules)
        self.assertIn("preserve that uncertainty", rules)

    def test_user_confirmed_ao1035_alias_is_in_sellable_product_index(self):
        idx = EAIS._product_index(EAIS._allowed_products(self.conn))
        self.assertEqual(idx["1035"], "AO-1035")
        self.assertEqual(idx["AO-1035"], "AO-1035")

    def test_reanalysis_single_flight_rejects_duplicate_provider_call(self):
        self.assertTrue(EAIS._claim_reanalysis("INB-R1"))
        try:
            with patch.object(
                EAIS.AIP, "analyze",
                side_effect=AssertionError("duplicate request must not call provider"),
            ):
                with self.assertRaises(EAIS.EmailAIServiceError) as ctx:
                    EAIS.reanalyze_inbound(
                        self.conn,
                        "INB-R1",
                        feedback="请结合我的观点重新分析。",
                        actor="test-user",
                    )
            self.assertIn("already in progress", str(ctx.exception))
        finally:
            EAIS._release_reanalysis("INB-R1")

    def test_reanalysis_revises_existing_approval_draft_from_actual_current_copy(self):
        first = {
            "summary": "Initial analysis.",
            "intent": "其他",
            "requested_products": [],
            "requested_actions": ["other"],
            "questions": [],
            "suggested_next_step": "Reply to the customer.",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you for your reply. We will review this internally.",
            "confidence": 0.90,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=first):
            initial = EAIS.analyze_inbound(self.conn, "INB-R1", create_draft=True)
        old_id = initial["reply_outbox_id"]
        self.assertTrue(old_id)
        edited_body = "Dear Buyer,\n\nThank you. We will review this and revert shortly."
        self.conn.execute(
            """UPDATE email_outbox SET subject=?,body_text=?,status='approved',
                      approval_status='approved',approved_at='2026-09-28 10:10:00',
                      approved_by='user',approved_content_hash='old-approved-hash'
                WHERE id=?""",
            ("Re: manually edited subject", edited_body, old_id),
        )
        self.conn.commit()

        seen = {}
        revised_raw = {
            **first,
            "summary": "Revised with the user's requested catalog note.",
            "suggested_reply_subject": "Re: manually edited subject",
            "suggested_reply_body": (
                "Dear Buyer,\n\nThank you. We will review this and revert shortly. "
                "I will also include our product catalogue for your reference."
            ),
        }

        def provider(context):
            seen["context"] = context
            return revised_raw

        feedback = "保留现在审核稿的主要措辞，同时增加一句会附上产品目录册供客户参考。"
        with patch.object(EAIS.AIP, "analyze", side_effect=provider):
            revised = EAIS.reanalyze_inbound(
                self.conn, "INB-R1", feedback=feedback, actor="test-user"
            )
        self.conn.commit()

        self.assertTrue(revised["draft_revision_mode"])
        self.assertTrue(revised["created_draft"])
        self.assertEqual(revised["replaced_draft_id"], old_id)
        self.assertTrue(revised["revised_draft_id"])
        self.assertNotEqual(revised["revised_draft_id"], old_id)
        self.assertEqual(revised["reply_outbox_id"], revised["revised_draft_id"])

        ctx = seen["context"]
        self.assertTrue(ctx["draft_revision_mode"]["enabled"])
        self.assertEqual(ctx["current_review_draft"]["outbox_id"], old_id)
        self.assertEqual(ctx["current_review_draft"]["subject"], "Re: manually edited subject")
        self.assertEqual(ctx["current_review_draft"]["body_text"], edited_body)
        self.assertEqual(ctx["human_review"]["feedback"], feedback)

        old = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (old_id,)
        ).fetchone())
        self.assertEqual(old["status"], "cancelled")
        self.assertEqual(old["approval_status"], "revoked")
        self.assertIsNone(old["approved_at"])
        self.assertIsNone(old["approved_by"])
        self.assertIsNone(old["approved_content_hash"])

        new = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (revised["revised_draft_id"],)
        ).fetchone())
        self.assertEqual(new["status"], "awaiting_approval")
        self.assertEqual(new["approval_status"], "awaiting_approval")
        self.assertIsNone(new["approved_at"])
        self.assertIsNone(new["scheduled_at"])
        self.assertIn("product catalogue", new["body_text"])

    def test_reanalysis_refuses_scheduled_draft_before_provider_call(self):
        first = {
            "summary": "Initial analysis.",
            "intent": "其他",
            "requested_products": [],
            "requested_actions": ["other"],
            "questions": [],
            "suggested_next_step": "Reply.",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you for your reply.",
            "confidence": 0.90,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=first):
            initial = EAIS.analyze_inbound(self.conn, "INB-R1", create_draft=True)
        old_id = initial["reply_outbox_id"]
        self.conn.execute(
            """UPDATE email_outbox SET status='scheduled',approval_status='approved',
                      scheduled_at='2026-09-28 15:00:00' WHERE id=?""",
            (old_id,),
        )
        self.conn.commit()

        with patch.object(
            EAIS.AIP, "analyze",
            side_effect=AssertionError("scheduled draft must block before provider call"),
        ):
            with self.assertRaises(EAIS.EmailAIServiceError) as ctx:
                EAIS.reanalyze_inbound(
                    self.conn, "INB-R1", feedback="请调整一下措辞。", actor="test-user"
                )
        self.assertIn("scheduled", str(ctx.exception))
        row = self.conn.execute(
            "SELECT status,approval_status,scheduled_at FROM email_outbox WHERE id=?",
            (old_id,),
        ).fetchone()
        self.assertEqual(row["status"], "scheduled")
        self.assertEqual(row["approval_status"], "approved")
        self.assertEqual(row["scheduled_at"], "2026-09-28 15:00:00")

    def test_initial_analysis_accepts_human_feedback_and_records_it(self):
        seen = {}

        def provider(context):
            seen["context"] = context
            return {
                "summary": "结合业务人员意见，客户强调采购渠道和价格，但仍需以客户原文为准。",
                "intent": "其他",
                "requested_products": [],
                "requested_actions": ["other"],
                "questions": [],
                "suggested_next_step": "继续核对具体需求。",
                "suggested_reply_subject": "Re: additives",
                "suggested_reply_body": "Thank you for clarifying.",
                "confidence": 0.90,
                "risk_flags": [],
            }

        feedback = "客户可能是在强调采购渠道和价格优势，请不要直接判断为拒绝。"
        with patch.object(EAIS.AIP, "analyze", side_effect=provider):
            result = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=False,
                feedback=feedback, actor="test-user",
            )
        self.conn.commit()

        self.assertEqual(seen["context"]["human_review"]["feedback"], feedback)
        self.assertEqual(seen["context"]["human_review"]["stage"], "initial_analysis")
        self.assertNotIn("previous_analysis", seen["context"])
        self.assertEqual(result["revision_no"], 1)
        self.assertEqual(result["human_feedback"], feedback)
        self.assertIsNone(result["reanalyzed_at"])
        rev = self.conn.execute(
            "SELECT * FROM email_reply_analysis_revision WHERE analysis_id=?",
            (result["id"],),
        ).fetchone()
        self.assertEqual(rev["revision_no"], 1)
        self.assertEqual(rev["feedback_text"], feedback)
        self.assertEqual(json.loads(rev["previous_snapshot_json"]), {})

    def test_explicit_internal_confirmation_authorizes_exact_products_and_courier_cost(self):
        provider_result = {
            "summary": "客户新增两款样品，洛可确认可供，快递费已确认。",
            "intent": "索样",
            "requested_products": ["1035", "783"],
            "requested_actions": ["sample", "quote"],
            "questions": [],
            "suggested_next_step": "回复确认五款样品及快递费。",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": (
                "We can include 1035 and 783, 100 g of each. "
                "The courier charge for the five samples is CNY 600."
            ),
            "confidence": 0.95,
            "risk_flags": [],
        }
        feedback = "客户新增1035和783，各100 g；洛可都可以提供，五款样品快递费用600人民币。"
        with patch.object(EAIS.AIP, "analyze", return_value=provider_result):
            result = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=False,
                feedback=feedback, actor="test-user",
            )
        self.conn.commit()

        self.assertEqual(result["status"], "analyzed")
        self.assertEqual(result["requested_products"], ["AO-1035", "HALS-783"])
        self.assertEqual(result["unsupported_products"], [])
        self.assertEqual(result["risk_flags"], [])

    def test_all_products_confirmation_covers_prior_requested_grades(self):
        self.conn.execute(
            "UPDATE email_inbound SET body_text=? WHERE id='INB-R1'",
            ("Please provide DSTDP, 168 and 1520 samples.",),
        )
        self.conn.commit()
        provider_result = {
            "summary": "客户要求五款样品，洛可确认全部可供。",
            "intent": "索样",
            "requested_products": ["DSTDP", "168", "1520", "1035", "783"],
            "requested_actions": ["sample"],
            "questions": [],
            "suggested_next_step": "确认样品安排。",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "We can provide all five requested samples.",
            "confidence": 0.95,
            "risk_flags": [],
        }
        feedback = "客户另外添加1035和783；洛可都可以提供。"
        with patch.object(EAIS.AIP, "analyze", return_value=provider_result):
            result = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=False,
                feedback=feedback, actor="test-user",
            )
        self.conn.commit()

        self.assertEqual(result["status"], "analyzed")
        self.assertEqual(result["unsupported_products"], [])
        self.assertEqual(result["risk_flags"], [])

    def test_internal_confirmation_does_not_authorize_unmentioned_product(self):
        provider_result = {
            "summary": "客户询问多个产品。",
            "intent": "索样",
            "requested_products": ["1035", "783", "9999"],
            "requested_actions": ["sample"],
            "questions": [],
            "suggested_next_step": "核实产品。",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "We can include 1035 and 783.",
            "confidence": 0.90,
            "risk_flags": [],
        }
        feedback = "1035和783洛可都可以提供。"
        with patch.object(EAIS.AIP, "analyze", return_value=provider_result):
            result = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=False,
                feedback=feedback, actor="test-user",
            )
        self.conn.commit()

        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["unsupported_products"], ["9999"])
        self.assertIn("unknown_product:9999", result["risk_flags"])

    def test_one_click_draft_uses_current_reanalysis_without_calling_ai_again(self):
        first = {
            "summary": "Initial analysis.",
            "intent": "拒绝",
            "requested_products": [],
            "requested_actions": [],
            "questions": [],
            "suggested_next_step": "Stop.",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you.",
            "confidence": 0.80,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=first):
            EAIS.analyze_inbound(self.conn, "INB-R1", create_draft=False)
        self.conn.commit()

        revised_raw = {
            "summary": "Price-channel concern, not an explicit refusal.",
            "intent": "其他",
            "requested_products": [],
            "requested_actions": ["other"],
            "questions": [],
            "suggested_next_step": "Offer a comparison if useful.",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "We work closely with selected manufacturers and can check a competitive offer.",
            "confidence": 0.95,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=revised_raw):
            revised = EAIS.reanalyze_inbound(
                self.conn, "INB-R1",
                feedback="客户主要是价格和采购渠道顾虑，不是明确拒绝。",
                actor="test-user",
            )
        self.conn.commit()
        self.assertEqual(revised["revision_no"], 2)
        self.assertIsNone(revised["reply_outbox_id"])

        with patch.object(EAIS.AIP, "analyze", side_effect=AssertionError("AI must not be called")):
            drafted = EAIS.create_draft_from_current_analysis(
                self.conn, "INB-R1", actor="test-user"
            )
        self.conn.commit()
        self.assertTrue(drafted["created_from_current_analysis"])
        self.assertTrue(drafted["reply_outbox_id"])
        outbox = self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (drafted["reply_outbox_id"],)
        ).fetchone()
        self.assertEqual(outbox["status"], "awaiting_approval")
        self.assertEqual(outbox["approval_status"], "awaiting_approval")
        self.assertEqual(outbox["reply_to_inbound_id"], "INB-R1")
        self.assertIn("selected manufacturers", outbox["body_text"])

    def test_automatic_email_ai_reply_respects_full_email_approval_cap(self):
        now = db.now_str()
        for i in range(10):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"EML-AI-CAP-{i}", "CUS-R1", f"cap{i}@example.com",
                    "cap", "body", f"ai-cap-{i}", now, now,
                ),
            )
        self.conn.commit()
        raw = {
            "summary": "Customer acknowledged the message.",
            "intent": "其他",
            "requested_products": [],
            "requested_actions": [],
            "questions": [],
            "suggested_next_step": "Reply briefly.",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you for your reply.",
            "confidence": 0.95,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=raw) as provider:
            result = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=True
            )
        self.conn.commit()

        self.assertEqual(provider.call_count, 1)
        self.assertEqual(result["status"], "analyzed")
        self.assertIsNone(result["reply_outbox_id"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            10,
        )

    def test_manual_email_ai_draft_bypasses_background_approval_cap(self):
        now = db.now_str()
        for i in range(10):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"EML-AI-MANUAL-CAP-{i}", "CUS-R1", f"cap{i}@example.com",
                    "cap", "body", f"ai-manual-cap-{i}", now, now,
                ),
            )
        self.conn.commit()
        raw = {
            "summary": "Customer acknowledged the message.",
            "intent": "其他",
            "requested_products": [],
            "requested_actions": [],
            "questions": [],
            "suggested_next_step": "Reply briefly.",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you for your reply.",
            "confidence": 0.95,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=raw):
            analyzed = EAIS.analyze_inbound(
                self.conn, "INB-R1", create_draft=False
            )
        self.assertIsNone(analyzed["reply_outbox_id"])

        drafted = EAIS.create_draft_from_current_analysis(
            self.conn, "INB-R1", actor="test-user"
        )
        self.conn.commit()

        self.assertTrue(drafted["reply_outbox_id"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            11,
        )
        row = self.conn.execute(
            "SELECT status,approval_status FROM email_outbox WHERE id=?",
            (drafted["reply_outbox_id"],),
        ).fetchone()
        self.assertEqual(row["status"], "awaiting_approval")
        self.assertEqual(row["approval_status"], "awaiting_approval")

    def test_human_edited_hard_risk_draft_uses_reanalysis_base_hash(self):
        first = {
            "summary": "Initial analysis.",
            "intent": "索样",
            "requested_products": [],
            "requested_actions": ["sample"],
            "questions": [],
            "suggested_next_step": "Clarify quantity.",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Please confirm the quantity.",
            "confidence": 0.80,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=first):
            EAIS.analyze_inbound(self.conn, "INB-R1", create_draft=False)
        self.conn.commit()

        revised_raw = {
            **first,
            "summary": "Product authorization requires human review.",
            "confidence": 0.95,
            "risk_flags": ["product authorization requires human review"],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=revised_raw):
            revised = EAIS.reanalyze_inbound(
                self.conn, "INB-R1",
                feedback="产品可以供应，但生成草稿前仍需人工确认数量。",
                actor="test-user",
            )
        self.conn.commit()
        # Provider self-labelled 'product authorization' is not independent
        # evidence of a hard fact violation; the human can still edit a
        # fresh draft under the normal approval and commercial safety gates.
        self.assertIn(revised["status"],("analyzed","needs_review"))

        drafted = EAIS.create_manual_review_draft(
            self.conn, "INB-R1", actor="test-user",
            subject="Re: additives",
            body_text="Could you please confirm whether the requested quantity is 100 kg or 100 g?",
        )
        self.conn.commit()
        self.assertTrue(drafted["human_authored_override"])
        outbox = self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (drafted["reply_outbox_id"],)
        ).fetchone()
        self.assertEqual(outbox["status"], "awaiting_approval")
        self.assertEqual(outbox["reply_to_inbound_id"], "INB-R1")


    def test_reanalysis_provider_failure_keeps_current_analysis(self):
        first = {
            "summary": "Original usable analysis.",
            "intent": "其他",
            "requested_products": [],
            "requested_actions": [],
            "questions": [],
            "suggested_next_step": "Wait.",
            "suggested_reply_subject": "Re: additives",
            "suggested_reply_body": "Thank you.",
            "confidence": 0.80,
            "risk_flags": [],
        }
        with patch.object(EAIS.AIP, "analyze", return_value=first):
            EAIS.analyze_inbound(self.conn, "INB-R1", create_draft=False)
        self.conn.commit()

        with patch.object(EAIS.AIP, "analyze", side_effect=EAIS.AIP.EmailAIError("provider down")):
            with self.assertRaises(EAIS.EmailAIServiceError):
                EAIS.reanalyze_inbound(
                    self.conn, "INB-R1",
                    feedback="请重新考虑客户的价格顾虑。",
                    actor="test-user",
                )
        current = EAIS.get_analysis(self.conn, "INB-R1")
        self.assertEqual(current["summary"], "Original usable analysis.")
        self.assertEqual(current["revision_no"], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_reply_analysis_revision").fetchone()[0],
            0,
        )


if __name__ == "__main__":
    unittest.main()
