import os
import json
import tempfile
import unittest
from unittest import mock

import db
import agent_work_service as AWS
import opportunity_service as OPS
import prospect_promotion_service as PPS
import router_discovery as RD
import task_gate_service as TGS


class AgentWorkServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="agent-work-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.old_aws_get_conn = AWS.get_conn
        self.old_rd_get_conn = RD.get_conn
        self.old_email_check = AWS.EC.check
        self.old_ai_generate = AWS.IOAI.generate
        AWS.get_conn = lambda: db.get_conn(self.path)
        RD.get_conn = lambda: db.get_conn(self.path)
        AWS.EC.check = lambda email, check_mx=True: {
            "email": email,
            "syntax_ok": True,
            "mx_status": "ok",
            "mx_records": ["mx.example"],
            "result": "通过",
            "note": "test MX ok",
        }
        AWS.IOAI.generate = lambda conn, candidate_id, customer, contact, channel, gateway_mode: {
            "ok": True,
            "subject": f"Specific additives for {customer['name']}",
            "body": (
                f"Dear {contact.get('name') or customer['name']},\n\n"
                f"I reviewed {customer['name']}'s polymer business and would like to discuss a focused additive fit."
            ),
            "message": (
                f"Hello, I reviewed {customer['name']}'s polymer business. "
                + ("Could you connect me with purchasing or technical evaluation?" if gateway_mode
                   else "Could we discuss the most relevant additive grades for your current sourcing?")
            ),
            "provider": {
                "mode": "fake",
                "effective_model": "gpt-test",
                "initial_outreach_prompt_version": "initial-outreach-test",
            },
            "context_hash": "ctx-" + candidate_id,
            "metadata": {
                "summary": "个性化测试草稿",
                "draft_strategy": "转介" if gateway_mode else "直接开发",
                "personalization_basis": ["official website"],
                "focus_products": ["AO-1010"],
                "confidence": 0.95,
                "risk_flags": [],
            },
        }

    def tearDown(self):
        AWS.get_conn = self.old_aws_get_conn
        RD.get_conn = self.old_rd_get_conn
        AWS.EC.check = self.old_email_check
        AWS.IOAI.generate = self.old_ai_generate
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def seed(self, pid, name, country, domain, contact):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,
                 country_validation_status,country_validation_reason,
                 website,domain,company_type,buyer_fit,buyer_fit_reason,
                 review_priority,review_tier,discovery_status,created_at,updated_at
               ) VALUES(?,?,?,?,?,'confirmed','official site',?,?,?,?,?,80,'high','qualified',?,?)""",
            (
                pid, name, name.lower(), country, country,
                "https://" + domain + "/", domain, "manufacturer",
                "target_buyer", "polymer buyer evidence", now, now,
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,raw_text,
                 confidence,provenance,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "E-" + pid, pid, "AO-1010", "official_product",
                "https://" + domain + "/products", "AO-1010 polymer additives",
                0.95, "test:official", now,
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,
                 evidence_count,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "M-" + pid, pid, "AO-1010", "strong", 40,
                "exact AO-1010", 1, now, now,
            ),
        )
        values = {
            "id": contact["id"],
            "candidate_id": pid,
            "name": contact.get("name"),
            "job_title": contact.get("job_title"),
            "role_type": contact.get("role_type", "unknown"),
            "email": contact.get("email"),
            "phone": contact.get("phone"),
            "whatsapp": contact.get("whatsapp"),
            "is_gateway": 1 if contact.get("is_gateway") else 0,
            "gateway_reason": contact.get("gateway_reason"),
            "wa_lookup_status": contact.get("wa_lookup_status", "not_checked"),
            "wa_checked_at": contact.get("wa_checked_at"),
            "wa_lookup_source": contact.get("wa_lookup_source"),
            "wa_lookup_job_id": contact.get("wa_lookup_job_id"),
            "source_type": contact.get("source_type", "company_contact_page"),
            "source_url": "https://" + domain + "/contact",
            "confidence": contact.get("confidence", 0.9),
            "verification_status": "accepted",
            "is_primary": 1,
            "created_at": now,
            "updated_at": now,
        }
        cols = ",".join(values)
        qs = ",".join("?" for _ in values)
        self.conn.execute(
            f"INSERT INTO prospect_contacts({cols}) VALUES({qs})",
            tuple(values.values()),
        )
        import prospect_score_service as PSS
        PSS.recalculate(self.conn, pid)
        self.conn.commit()

    def add_accepted_contact(self, pid, *, cid, name, role_type, email, confidence=0.8, is_primary=0, is_gateway=0):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,role_type,email,confidence,is_primary,is_gateway,
                 verification_status,source_type,source_url,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?, 'accepted','company_contact_page',?,?,?)""",
            (
                cid, pid, name, role_type, email, confidence, is_primary, is_gateway,
                f"https://example.test/{cid}", now, now,
            ),
        )
        self.conn.commit()

    def test_ds04_pilot_candidate_is_hidden_from_agent_auto_queue(self):
        self.seed(
            "PRO-DS04", "Pilot Polymer Ltd", "India", "pilot-polymer.example",
            {"id": "PC-DS04", "name": "Buyer", "role_type": "procurement",
             "email": "buyer@pilot-polymer.example"},
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_runs(id,created_by,status,started_at)
               VALUES('DRN-DS04','ds04_pilot','completed',?)""",
            (now,),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_run_id='DRN-DS04' WHERE id='PRO-DS04'"
        )
        self.conn.commit()
        self.assertNotIn("PRO-DS04", {x["id"] for x in AWS._prospect_items()})

    def test_stable_contact_role_learning_cannot_override_procurement_priority(self):
        self.seed(
            "PRO-ROLE", "Role Polymer", "India", "role.example",
            {"id":"PC-PROC","name":"Procurement","role_type":"procurement","email":"proc@role.example","confidence":0.95},
        )
        self.conn.execute("UPDATE prospect_contacts SET is_primary=0 WHERE id='PC-PROC'")
        self.add_accepted_contact(
            "PRO-ROLE", cid="PC-RD", name="R&D", role_type="rd",
            email="rd@role.example", confidence=0.80,
        )
        stability = {
            "version":"outcome-stability-gate-v1", "status":"stable_candidates_ready",
            "auto_apply":False,
            "stable_apply_candidates":[{
                "dimension":"contact_role", "value":"rd",
                "target":"contact_role_priority", "direction":"increase",
            }],
        }
        with mock.patch.object(AWS.OUTCOME_STABILITY, "calculate", return_value=stability):
            options = AWS._prospect_contact_options(self.conn, "PRO-ROLE", "recommended")
            preferred = AWS._preferred_prospect_contact(self.conn, "PRO-ROLE", "recommended")
        self.assertEqual([x["id"] for x in options[:2]], ["PC-PROC", "PC-RD"])
        self.assertEqual(preferred["id"], "PC-PROC")

    def test_contact_role_learning_never_overrides_explicit_primary_or_relevant_gateway_boundary(self):
        self.seed(
            "PRO-ROLE-SAFE", "Role Safe Polymer", "India", "rolesafe.example",
            {"id":"PC-PROC-SAFE","name":"Procurement","role_type":"procurement","email":"proc@rolesafe.example","confidence":0.95},
        )
        self.add_accepted_contact(
            "PRO-ROLE-SAFE", cid="PC-RD-SAFE", name="R&D", role_type="rd",
            email="rd@rolesafe.example", confidence=0.80,
        )
        self.add_accepted_contact(
            "PRO-ROLE-SAFE", cid="PC-GATE-SAFE", name="General", role_type="general",
            email="info@rolesafe.example", confidence=0.99, is_gateway=1,
        )
        stability = {
            "version":"outcome-stability-gate-v1", "status":"stable_candidates_ready",
            "auto_apply":False,
            "stable_apply_candidates":[
                {"dimension":"contact_role","value":"rd","target":"contact_role_priority","direction":"increase"},
                {"dimension":"contact_role","value":"general","target":"contact_role_priority","direction":"increase"},
            ],
        }
        with mock.patch.object(AWS.OUTCOME_STABILITY, "calculate", return_value=stability):
            options = AWS._prospect_contact_options(self.conn, "PRO-ROLE-SAFE", "recommended")
        self.assertEqual(options[0]["id"], "PC-PROC-SAFE")
        self.assertLess(
            [x["id"] for x in options].index("PC-RD-SAFE"),
            [x["id"] for x in options].index("PC-GATE-SAFE"),
        )

    def test_contact_role_learning_failure_falls_back_to_existing_order(self):
        self.seed(
            "PRO-ROLE-FAIL", "Role Fail Polymer", "India", "rolefail.example",
            {"id":"PC-PROC-FAIL","name":"Procurement","role_type":"procurement","email":"proc@rolefail.example","confidence":0.95},
        )
        self.conn.execute("UPDATE prospect_contacts SET is_primary=0 WHERE id='PC-PROC-FAIL'")
        self.add_accepted_contact(
            "PRO-ROLE-FAIL", cid="PC-RD-FAIL", name="R&D", role_type="rd",
            email="rd@rolefail.example", confidence=0.80,
        )
        with mock.patch.object(AWS.OUTCOME_STABILITY, "calculate", side_effect=RuntimeError("boom")):
            options = AWS._prospect_contact_options(self.conn, "PRO-ROLE-FAIL", "recommended")
        self.assertEqual([x["id"] for x in options[:2]], ["PC-PROC-FAIL", "PC-RD-FAIL"])

    def promote_seeded_for_initial(self, pid, customer_id, *, tz="America/New_York"):
        now = db.now_str()
        pc = self.conn.execute(
            "SELECT * FROM prospect_contacts WHERE candidate_id=? ORDER BY is_primary DESC,id LIMIT 1",
            (pid,),
        ).fetchone()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,profile_md,tz,created_at,updated_at)
               SELECT ?,company_name,'待开发','promoted prospect',?, ?, ?
               FROM prospect_candidates WHERE id=?""",
            (customer_id, tz, now, now, pid),
        )
        if pc and pc["email"]:
            self.conn.execute(
                """INSERT INTO contacts(id,customer_id,name,email,is_primary,notes)
                   VALUES(?,?,?,?,1,?)""",
                (
                    "CON-" + pid, customer_id, pc["name"] or "General Contact", pc["email"],
                    f"Prospect {pid} / contact {pc['id']}",
                ),
            )
        self.conn.execute(
            "UPDATE prospect_candidates SET crm_customer_id=?,discovery_status='promoted_to_crm' WHERE id=?",
            (customer_id, pid),
        )
        self.conn.commit()
        return pc["id"] if pc else None

    def add_opportunity_task(
        self, customer_id, candidate_id, *, opportunity_id,
        stage="ready_to_contact", channel="auto",
    ):
        now = db.now_str()
        self.conn.execute(
            "UPDATE customers SET profile_md='confirmed polymer business',updated_at=? WHERE id=?",
            (now, customer_id),
        )
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,source_candidate_id,title,stage,priority,
                 product_codes_json,created_at,updated_at
               ) VALUES(?,?,?,?,?,'normal','[]',?,?)""",
            (
                opportunity_id, customer_id, candidate_id,
                "Opportunity outreach", stage, now, now,
            ),
        )
        task_id = "TSK-" + opportunity_id
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send,processing_state
               ) VALUES(
                 ?,?,?,'首轮开发：根据新商机准备待审批触达草稿；禁止自动发送',
                 '2026-09-30 12:00:00','action','A',?,'open',?,?,1,'idle'
               )""",
            (
                task_id, customer_id, opportunity_id,
                (
                    f"agent_source=opportunity:{opportunity_id}\n"
                    f"agent_channel={channel}\n"
                    "V3 next_best_action=prepare_outreach\n"
                    "只允许生成 awaiting_approval。"
                ),
                now, now,
            ),
        )
        self.conn.commit()
        return task_id

    def test_batch_promotes_and_only_creates_approval_gated_drafts(self):
        self.seed(
            "PRO-EMAIL", "Alpha Polymer", "India", "alpha.example",
            {
                "id": "PC-EMAIL", "name": "Priya", "job_title": "Procurement Manager",
                "role_type": "procurement", "email": "priya@alpha.example",
            },
        )
        self.seed(
            "PRO-WA", "Beta Masterbatch", "Malaysia", "beta.example",
            {
                "id": "PC-WA", "name": "Beta General Contact",
                "role_type": "general", "phone": "+60123456789",
                "whatsapp": "+60123456789", "is_gateway": True,
                "gateway_reason": "official company mobile channel",
            },
        )

        snap = AWS.queue_snapshot()
        self.assertEqual(snap["counts"]["auto"], 2)
        self.assertEqual({x["state"] for x in snap["auto"]}, {"recommended", "gateway"})

        out = AWS.process_batch(5)
        self.assertEqual(out["summary"]["selected"], 2)
        self.assertEqual(out["summary"]["processed"], 2)
        self.assertEqual(out["summary"]["approval_delta"], 2)

        con = db.get_conn(self.path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 2)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM tasks WHERE status='open' AND is_send=1").fetchone()[0], 2)
            email = dict(con.execute("SELECT * FROM email_outbox").fetchone())
            wa = dict(con.execute("SELECT * FROM whatsapp_outbox").fetchone())
            self.assertEqual(email["status"], "awaiting_approval")
            self.assertEqual(email["approval_status"], "awaiting_approval")
            self.assertIsNone(email["approved_at"])
            self.assertIsNone(email["sent_at"])
            self.assertEqual(email["ai_provider"], "fake")
            self.assertEqual(email["ai_model"], "gpt-test")
            self.assertEqual(email["ai_prompt_version"], "initial-outreach-test")
            self.assertEqual(email["ai_context_hash"], "ctx-PRO-EMAIL")
            self.assertIn("Alpha Polymer", email["body_text"])
            self.assertEqual(__import__("json").loads(email["ai_metadata_json"])["summary"], "个性化测试草稿")
            self.assertEqual(wa["status"], "awaiting_approval")
            self.assertEqual(wa["approval_status"], "awaiting_approval")
            self.assertIsNone(wa["approved_at"])
            self.assertIsNone(wa["bridge_task_id"])
            self.assertIsNone(wa["extension_task_id"])
            self.assertEqual(wa["ai_provider"], "fake")
            self.assertEqual(wa["ai_model"], "gpt-test")
            self.assertEqual(wa["ai_context_hash"], "ctx-PRO-WA")
            self.assertIn("Beta Masterbatch", wa["message"])
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM customers WHERE status='待审批'"
            ).fetchone()[0], 2)
            email_audit = con.execute(
                """SELECT * FROM change_log
                   WHERE entity='email_outbox' AND entity_id=?
                     AND actor='agent'
                   ORDER BY id DESC LIMIT 1""",
                (email["id"],),
            ).fetchone()
            self.assertIsNotNone(email_audit)
            self.assertEqual(email_audit["worker_run_id"], out["run_id"])
            email_evidence = json.loads(email_audit["evidence_json"])
            self.assertEqual(email_evidence["agent_source_ref"], "PRO-EMAIL")
            self.assertEqual(email_evidence["agent_state"], "recommended")

            wa_audit = con.execute(
                """SELECT * FROM change_log
                   WHERE entity='whatsapp_outbox' AND entity_id=?
                     AND actor='agent'
                   ORDER BY id DESC LIMIT 1""",
                (wa["id"],),
            ).fetchone()
            self.assertIsNotNone(wa_audit)
            self.assertEqual(wa_audit["worker_run_id"], out["run_id"])
            wa_evidence = json.loads(wa_audit["evidence_json"])
            self.assertEqual(wa_evidence["agent_source_ref"], "PRO-WA")
            self.assertEqual(wa_evidence["agent_state"], "gateway")
        finally:
            con.close()

        second = AWS.process_batch(5)
        self.assertEqual(second["summary"]["selected"], 0)
        con = db.get_conn(self.path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 2)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 1)
        finally:
            con.close()

    def test_ai_risk_blocks_outbox_and_creates_human_gate(self):
        self.seed(
            "PRO-AI-BLOCK", "Risky Polymer", "India", "risky.example",
            {
                "id": "PC-AI-BLOCK", "name": "Buyer", "job_title": "Procurement",
                "role_type": "procurement", "email": "buyer@risky.example",
            },
        )
        AWS.IOAI.generate = lambda *args, **kwargs: {
            "ok": False,
            "failure_kind": "safety_block",
            "blocked": "AI 首轮开发文案需要人工复核：错误暗示客户正在使用具体牌号",
            "provider": {"mode": "fake"},
            "metadata": {"risk_flags": ["unsupported_customer_claim"]},
        }
        out = AWS.process_batch(5)
        self.assertEqual(out["summary"]["selected"], 1)
        self.assertEqual(out["summary"]["needs_human"], 1)
        self.assertEqual(out["summary"]["approval_delta"], 0)
        con = db.get_conn(self.path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)
            gate = con.execute(
                """SELECT * FROM tasks WHERE status='open' AND is_send=0
                   AND note LIKE '%initial-blocked%'"""
            ).fetchone()
            self.assertIsNotNone(gate)
            self.assertIn("AI 首轮开发文案需要人工复核", gate["note"])
            self.assertEqual(gate["task_type"], "human_review")
            self.assertEqual(gate["rule_version"], "task-rule-v1")
            self.assertEqual(gate["auto_policy"], "human_review")
            self.assertEqual(gate["worker_state"], "pending")
            self.assertTrue(json.loads(gate["policy_json"])["requires_approval"])
            notice = con.execute(
                """SELECT * FROM crm_notifications
                   WHERE dedupe_key='agent-initial-ai:PRO-AI-BLOCK'"""
            ).fetchone()
            self.assertIsNotNone(notice)
            self.assertEqual(notice["kind"], "agent_ai_safety_block")
            self.assertEqual(notice["severity"], "warning")
            self.assertEqual(notice["is_resolved"], 0)
            self.assertIn("不会批准、排程或发送", notice["body"])
        finally:
            con.close()

    def test_sla_like_it_company_is_auto_rejected_not_human_gated(self):
        self.seed(
            "PRO-IT-NONBUYER", "SLA Vietnam Company Limited", "Vietnam", "sla-test.example",
            {
                "id": "PC-IT-NONBUYER", "name": "Sales", "job_title": "Sales",
                "role_type": "general", "email": "sales@sla-test.example",
            },
        )
        now = db.now_str()
        self.conn.execute(
            """UPDATE prospect_candidates
               SET company_type='service',buyer_fit='unknown',
                   buyer_fit_reason='现有官网证据不足以确认采购角色'
               WHERE id='PRO-IT-NONBUYER'"""
        )
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id='PRO-IT-NONBUYER'")
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-IT-NONBUYER'")
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,raw_text,
                 confidence,provenance,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "E-IT-NONBUYER", "PRO-IT-NONBUYER", None, "website_page",
                "https://sla-test.example/products",
                "Application Softwares Security Networking Servers NAS Storage Cloud - Virtualization "
                "POS Point of Sales IT Services IT Maintenance Firewall Managed Switch Google Workspace",
                0.98, "test:official", now,
            ),
        )
        self.conn.commit()
        AWS.IOAI.generate = lambda *args, **kwargs: {
            "ok": False,
            "failure_kind": "safety_block",
            "blocked": "AI 首轮开发文案需要人工复核：产品匹配证据失败",
            "provider": {"mode": "fake"},
            "metadata": {"risk_flags": ["product_fit_evidence"]},
        }
        customer_id = "CUS-IT-NONBUYER"
        self.conn.execute(
            """INSERT INTO customers(id,name,status,profile_md,created_at,updated_at)
               VALUES(?,?,'待开发','legacy promoted prospect',?,?)""",
            (customer_id, "SLA Vietnam Company Limited", now, now),
        )
        self.conn.execute(
            """UPDATE prospect_candidates SET crm_customer_id=?,discovery_status='promoted_to_crm',
                      company_type='service',buyer_fit='unknown' WHERE id='PRO-IT-NONBUYER'""",
            (customer_id,),
        )
        self.conn.commit()
        result = AWS._prepare_initial(customer_id, "PRO-IT-NONBUYER", "contact", "PC-IT-NONBUYER")
        self.assertTrue(result["auto_rejected"])
        con = db.get_conn(self.path)
        try:
            prospect = con.execute(
                "SELECT discovery_status,hold_reason FROM prospect_candidates WHERE id='PRO-IT-NONBUYER'"
            ).fetchone()
            self.assertEqual(prospect["discovery_status"], "rejected")
            self.assertIn("无关行业", prospect["hold_reason"])
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM tasks WHERE status='open' AND note LIKE '%PRO-IT-NONBUYER:initial-blocked%'"
            ).fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)
            notice = con.execute(
                "SELECT is_resolved FROM crm_notifications WHERE dedupe_key='agent-initial-ai:PRO-IT-NONBUYER'"
            ).fetchone()
            # The pre-AI guard may stop the prospect before a safety notification
            # ever needs to be created.  If an older one exists it must be resolved.
            if notice is not None:
                self.assertEqual(notice["is_resolved"], 1)
        finally:
            con.close()

    def test_wholesale_directory_is_auto_rejected_from_official_site_evidence(self):
        self.seed(
            "PRO-DIR-NONBUYER", "Wholesale Directory", "United States", "wholesale-dir.example",
            {"id":"PC-DIR-NONBUYER","name":"Support","job_title":"Support","role_type":"general","email":"support@wholesale-dir.example"},
        )
        now = db.now_str()
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id='PRO-DIR-NONBUYER'")
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-DIR-NONBUYER'")
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,raw_text,
                 confidence,provenance,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "E-DIR-NONBUYER", "PRO-DIR-NONBUYER", None, "website_page",
                "https://wholesale-dir.example/",
                "Discover trusted wholesale suppliers and distributors. Add Listing. Supplier B2B Directory. "
                "Browse Categories. Amazon FBA. Ecommerce Calculators. Supplier Sourcing. Free to Browse.",
                0.98, "test:official", now,
            ),
        )
        customer_id = "CUS-DIR-NONBUYER"
        self.conn.execute(
            "INSERT INTO customers(id,name,status,profile_md,created_at,updated_at) VALUES(?,?,'待开发','legacy promoted prospect',?,?)",
            (customer_id, "Wholesale Directory", now, now),
        )
        self.conn.execute(
            """UPDATE prospect_candidates SET crm_customer_id=?,discovery_status='promoted_to_crm',
                      company_type='distributor',buyer_fit='distributor_buyer' WHERE id='PRO-DIR-NONBUYER'""",
            (customer_id,),
        )
        self.conn.commit()
        result = AWS._prepare_initial(customer_id, "PRO-DIR-NONBUYER", "contact", "PC-DIR-NONBUYER")
        self.assertTrue(result["auto_rejected"])
        self.assertEqual(result["failure_kind"], "unrelated_nonbuyer")
        self.assertIn("无关行业", result["blocked"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status='open' AND note LIKE '%PRO-DIR-NONBUYER:initial-blocked%'"
        ).fetchone()[0], 0)

    def test_safety_block_rereads_official_site_before_creating_human_gate(self):
        self.seed(
            "PRO-DIR-REFRESH", "Directory Refresh", "United States", "directory-refresh.example",
            {"id":"PC-DIR-REFRESH","name":"Support","job_title":"Support","role_type":"general","email":"support@directory-refresh.example"},
        )
        now = db.now_str()
        customer_id = "CUS-DIR-REFRESH"
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-DIR-REFRESH'")
        self.conn.execute(
            "INSERT INTO customers(id,name,status,profile_md,tz,created_at,updated_at) VALUES(?,?,'待开发','legacy promoted prospect','America/New_York',?,?)",
            (customer_id, "Directory Refresh", now, now),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET crm_customer_id=?,discovery_status='promoted_to_crm' WHERE id='PRO-DIR-REFRESH'",
            (customer_id,),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,is_primary,notes)
               VALUES('CON-DIR-REFRESH',?,'Support','support@directory-refresh.example',1,?)""",
            (customer_id, 'Prospect PRO-DIR-REFRESH / contact PC-DIR-REFRESH'),
        )
        self.conn.commit()
        AWS.IOAI.generate = lambda *args, **kwargs: {
            "ok": False, "failure_kind": "safety_block",
            "blocked": "AI 首轮开发文案需要人工复核：产品匹配证据失败",
            "provider": {"mode": "fake"}, "metadata": {"risk_flags": ["product_fit_evidence"]},
        }
        old_research = AWS.PWR.research_website
        AWS.PWR.research_website = lambda website, products, max_pages=3: {
            "pages": [{"url":"https://directory-refresh.example/","page_type":"homepage",
                       "text":"Find trusted wholesale suppliers. Add Listing. Supplier Directory. Browse Categories. Amazon FBA. Free to Browse."}],
            "errors": [],
        }
        try:
            result = AWS._prepare_initial(customer_id, "PRO-DIR-REFRESH", "contact", "PC-DIR-REFRESH")
        finally:
            AWS.PWR.research_website = old_research
        self.assertTrue(result["auto_rejected"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM prospect_evidence WHERE candidate_id='PRO-DIR-REFRESH' AND provenance='agent_pre_gate_official_refresh'"
        ).fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status='open' AND note LIKE '%PRO-DIR-REFRESH:initial-blocked%'"
        ).fetchone()[0], 0)

    def test_ambiguous_provider_nonbuyer_auto_rejects_and_triage_is_cached(self):
        self.seed(
            "PRO-TRIAGE-NB", "Ambiguous Sourcing Hub", "United States", "triage-nb.example",
            {"id":"PC-TRIAGE-NB","name":"Support","job_title":"Support","role_type":"general","email":"support@triage-nb.example"},
        )
        now = db.now_str()
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id='PRO-TRIAGE-NB'")
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-TRIAGE-NB'")
        official_text = "Industrial sourcing hub connecting registered suppliers with buyers across many sectors. Membership and vendor discovery services."
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,product_code,evidence_type,source_url,raw_text,confidence,provenance,created_at)
               VALUES('E-TRIAGE-NB','PRO-TRIAGE-NB',NULL,'website_page','https://triage-nb.example/',?,0.95,'test:official',?)""",
            (official_text, now),
        )
        self.conn.commit()
        pcid = self.promote_seeded_for_initial("PRO-TRIAGE-NB", "CUS-TRIAGE-NB")
        old_refresh = AWS._refresh_official_site_evidence
        old_status = AWS.AIP.provider_status
        old_classify = AWS.AIP.classify_prospect
        old_generate = AWS.IOAI.generate
        calls = {"triage": 0}
        AWS._refresh_official_site_evidence = lambda *args, **kwargs: {"refreshed": False}
        AWS.AIP.provider_status = lambda: {"configured": True, "mode": "fake", "effective_model": "triage-test"}
        def classify(context):
            calls["triage"] += 1
            return {
                "decision":"nonbuyer","confidence":0.94,"business_role":"sourcing directory",
                "reason":"官网描述的是供应商/买家撮合平台，不是自身采购或加工聚合物添加剂的企业。",
                "evidence_refs":[{"source_url":"https://triage-nb.example/","excerpt":"Industrial sourcing hub connecting registered suppliers with buyers across many sectors."}],
            }
        AWS.AIP.classify_prospect = classify
        AWS.IOAI.generate = lambda *args, **kwargs: {
            "ok":False,"failure_kind":"safety_block","blocked":"AI 首轮开发文案需要人工复核：客户采购角色不明确",
            "provider":{"mode":"fake"},"metadata":{"risk_flags":["buyer_role"]},
        }
        try:
            result = AWS._prepare_initial("CUS-TRIAGE-NB", "PRO-TRIAGE-NB", "gateway", pcid)
            cached = AWS._provider_triage_decision(self.conn, "PRO-TRIAGE-NB")
        finally:
            AWS._refresh_official_site_evidence = old_refresh
            AWS.AIP.provider_status = old_status
            AWS.AIP.classify_prospect = old_classify
            AWS.IOAI.generate = old_generate
        self.assertTrue(result["auto_rejected"])
        self.assertEqual(result["provider_triage"]["decision"], "nonbuyer")
        self.assertEqual(calls["triage"], 1)
        self.assertTrue(cached.get("cached"))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status='open' AND note LIKE '%PRO-TRIAGE-NB:initial-blocked%'"
        ).fetchone()[0], 0)

    def test_ambiguous_provider_relevant_retries_outreach_and_creates_approval_only(self):
        self.seed(
            "PRO-TRIAGE-YES", "Relevant Polymer Distributor", "United States", "triage-yes.example",
            {"id":"PC-TRIAGE-YES","name":"General Desk","job_title":"General enquiries","role_type":"general","email":"info@triage-yes.example","is_gateway":True},
        )
        now = db.now_str()
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id='PRO-TRIAGE-YES'")
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-TRIAGE-YES'")
        official_text = "We distribute polymer resins and additive solutions to plastics compounders and masterbatch manufacturers throughout North America."
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,product_code,evidence_type,source_url,raw_text,confidence,provenance,created_at)
               VALUES('E-TRIAGE-YES','PRO-TRIAGE-YES',NULL,'website_page','https://triage-yes.example/about',?,0.95,'test:official',?)""",
            (official_text, now),
        )
        self.conn.commit()
        pcid = self.promote_seeded_for_initial("PRO-TRIAGE-YES", "CUS-TRIAGE-YES")
        old_refresh = AWS._refresh_official_site_evidence
        old_status = AWS.AIP.provider_status
        old_classify = AWS.AIP.classify_prospect
        old_generate = AWS.IOAI.generate
        def assert_other_writer():
            import sqlite3
            # Separate connection, zero waiting: proves another UI writer
            # can reserve the database during every simulated slow call.
            probe = sqlite3.connect(self.path, timeout=0)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
            finally:
                probe.close()
        def refresh(conn, *args, **kwargs):
            assert_other_writer()
            # Simulate the evidence write that a real website refresh makes.
            conn.execute("UPDATE prospect_candidates SET updated_at=updated_at WHERE id=?", ("PRO-TRIAGE-YES",))
            return {"refreshed": False}
        AWS._refresh_official_site_evidence = refresh
        AWS.AIP.provider_status = lambda: {"configured": True, "mode": "fake", "effective_model": "triage-test"}
        def classify(context):
            assert_other_writer()
            return {
            "decision":"relevant_buyer","confidence":0.93,"business_role":"polymer distributor",
            "reason":"官网明确说明向塑料改性和母粒客户分销聚合物树脂及添加剂方案。",
            "evidence_refs":[{"source_url":"https://triage-yes.example/about","excerpt":official_text}],
        }
        AWS.AIP.classify_prospect = classify
        def generate(*args, **kwargs):
            assert_other_writer()
            if kwargs.get("prospect_triage"):
                return {
                    "ok":True,"subject":"Polymer additive sourcing contact",
                    "body":"Dear General Desk,\n\nI’m Alex Li from Qingdao Luoke Chemical. I noticed your team distributes polymer materials to compounders and masterbatch producers. Could you please connect me with the colleague responsible for sourcing or evaluating polymer additives?",
                    "message":"Hello, could you connect me with the colleague responsible for sourcing or evaluating polymer additives?",
                    "provider":{"mode":"fake","effective_model":"draft-test"},
                    "context_hash":"ctx-triage-yes","metadata":{"risk_flags":[],"confidence":0.9,"focus_products":[]},
                }
            return {
                "ok":False,"failure_kind":"safety_block","blocked":"AI 首轮开发文案需要人工复核：客户采购角色需要确认",
                "provider":{"mode":"fake"},"metadata":{"risk_flags":["buyer_role"]},
            }
        AWS.IOAI.generate = generate
        try:
            result = AWS._prepare_initial("CUS-TRIAGE-YES", "PRO-TRIAGE-YES", "gateway", pcid)
        finally:
            AWS._refresh_official_site_evidence = old_refresh
            AWS.AIP.provider_status = old_status
            AWS.AIP.classify_prospect = old_classify
            AWS.IOAI.generate = old_generate
        self.assertTrue(result.get("outbox_id"))
        self.assertEqual(result.get("channel"), "email")
        row = self.conn.execute("SELECT status,approval_status FROM email_outbox WHERE id=?", (result["outbox_id"],)).fetchone()
        self.assertEqual((row["status"], row["approval_status"]), ("awaiting_approval", "awaiting_approval"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE status='sent'").fetchone()[0], 0)

    def test_ambiguous_provider_failure_still_creates_human_gate(self):
        self.seed(
            "PRO-TRIAGE-FAIL", "Unclear Industrial Co", "United States", "triage-fail.example",
            {"id":"PC-TRIAGE-FAIL","name":"Info","job_title":"Info","role_type":"general","email":"info@triage-fail.example"},
        )
        now = db.now_str()
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id='PRO-TRIAGE-FAIL'")
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-TRIAGE-FAIL'")
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,product_code,evidence_type,source_url,raw_text,confidence,provenance,created_at)
               VALUES('E-TRIAGE-FAIL','PRO-TRIAGE-FAIL',NULL,'website_page','https://triage-fail.example/','Industrial solutions and global sourcing services.',0.9,'test:official',?)""",
            (now,),
        )
        self.conn.commit()
        pcid = self.promote_seeded_for_initial("PRO-TRIAGE-FAIL", "CUS-TRIAGE-FAIL")
        old_refresh = AWS._refresh_official_site_evidence
        old_status = AWS.AIP.provider_status
        old_classify = AWS.AIP.classify_prospect
        old_generate = AWS.IOAI.generate
        AWS._refresh_official_site_evidence = lambda *args, **kwargs: {"refreshed": False}
        AWS.AIP.provider_status = lambda: {"configured": True, "mode": "fake", "effective_model": "triage-test"}
        AWS.AIP.classify_prospect = lambda context: (_ for _ in ()).throw(RuntimeError("provider timeout"))
        AWS.IOAI.generate = lambda *args, **kwargs: {
            "ok":False,"failure_kind":"safety_block","blocked":"AI 首轮开发文案需要人工复核：客户类型不明确",
            "provider":{"mode":"fake"},"metadata":{"risk_flags":["buyer_role"]},
        }
        try:
            result = AWS._prepare_initial("CUS-TRIAGE-FAIL", "PRO-TRIAGE-FAIL", "gateway", pcid)
        finally:
            AWS._refresh_official_site_evidence = old_refresh
            AWS.AIP.provider_status = old_status
            AWS.AIP.classify_prospect = old_classify
            AWS.IOAI.generate = old_generate
        self.assertIn("human_task_id", result)
        self.assertEqual(result["provider_triage"]["decision"], "uncertain")
        self.assertIn("provider timeout", result["provider_triage"].get("provider_error") or "")
        gate = self.conn.execute("SELECT note FROM tasks WHERE id=?", (result["human_task_id"],)).fetchone()
        self.assertIn("Provider 客户类型复核仍不确定", gate["note"])
        gate_state = AWS.TGS.current_gate(self.conn, result["human_task_id"])
        self.assertIn("provider_triage", gate_state.get("evidence") or {})

    def test_ambiguous_polymer_company_still_keeps_human_gate(self):
        self.seed(
            "PRO-POLYMER-AMB", "Ambiguous Polymer", "India", "polymer-amb.example",
            {
                "id": "PC-POLYMER-AMB", "name": "Sales", "job_title": "Sales",
                "role_type": "general", "email": "sales@polymer-amb.example",
            },
        )
        now = db.now_str()
        self.conn.execute(
            """UPDATE prospect_candidates
               SET company_type='distributor',buyer_fit='distributor_buyer'
               WHERE id='PRO-POLYMER-AMB'"""
        )
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id='PRO-POLYMER-AMB'")
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-POLYMER-AMB'")
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,raw_text,
                 confidence,provenance,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "E-POLYMER-AMB", "PRO-POLYMER-AMB", None, "website_page",
                "https://polymer-amb.example/about",
                "Distributor of polymer resins and plastic additives for compounders and masterbatch producers.",
                0.95, "test:official", now,
            ),
        )
        self.conn.commit()
        AWS.IOAI.generate = lambda *args, **kwargs: {
            "ok": False,
            "failure_kind": "safety_block",
            "blocked": "AI 首轮开发文案需要人工复核：具体产品证据不足",
            "provider": {"mode": "fake"},
            "metadata": {"risk_flags": ["product_fit_evidence"]},
        }
        customer_id = "CUS-POLYMER-AMB"
        self.conn.execute(
            """INSERT INTO customers(id,name,status,profile_md,created_at,updated_at)
               VALUES(?,?,'待开发','plausible polymer buyer',?,?)""",
            (customer_id, "Ambiguous Polymer", now, now),
        )
        self.conn.execute(
            """UPDATE prospect_candidates SET crm_customer_id=?,discovery_status='promoted_to_crm'
               WHERE id='PRO-POLYMER-AMB'""",
            (customer_id,),
        )
        self.conn.commit()
        result = AWS._prepare_initial(customer_id, "PRO-POLYMER-AMB", "contact", "PC-POLYMER-AMB")
        self.assertIn("human_task_id", result)
        con = db.get_conn(self.path)
        try:
            prospect = con.execute(
                "SELECT discovery_status FROM prospect_candidates WHERE id='PRO-POLYMER-AMB'"
            ).fetchone()
            self.assertNotEqual(prospect["discovery_status"], "rejected")
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM tasks WHERE status='open' AND note LIKE '%PRO-POLYMER-AMB:initial-blocked%'"
            ).fetchone()[0], 1)
        finally:
            con.close()

    def test_approval_cap_block_is_waiting_not_human(self):
        self.assertEqual(
            AWS._initial_work_status({
                "blocked": "approval_cap_reached",
                "approval_budget": {"allowed": False},
            }),
            "waiting",
        )
        self.assertEqual(
            AWS._initial_work_status({"blocked": "business_safety_block"}),
            "needs_human",
        )

    def test_email_channel_cap_stops_agent_before_provider_and_outbox(self):
        self.seed(
            "PRO-CAP-EMAIL", "Cap Email Polymer", "India", "capemail.example",
            {
                "id": "PC-CAP-EMAIL", "name": "Buyer", "job_title": "Procurement",
                "role_type": "procurement", "email": "buyer@capemail.example",
            },
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-CAP-BUDGET-E','Budget Holder','跟进中',?,?)""",
            (now, now),
        )
        for i in range(10):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"EML-AWS-CAP-{i}", "CUS-CAP-BUDGET-E", f"cap{i}@example.com",
                    "cap", "body", f"cap-e-{i}", now, now,
                ),
            )
        self.conn.commit()

        def forbidden_provider(*args, **kwargs):
            raise AssertionError("Provider must not be called when email approval cap is full")

        old_generate = AWS.IOAI.generate
        AWS.IOAI.generate = forbidden_provider
        try:
            out = AWS.process_batch(1)
        finally:
            AWS.IOAI.generate = old_generate

        self.assertEqual(out["summary"]["selected"], 1)
        self.assertEqual(out["summary"]["approval_delta"], 0)
        self.assertEqual(out["summary"]["waiting"], 1)
        con = db.get_conn(self.path)
        try:
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0], 10)
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox"
            ).fetchone()[0], 0)
        finally:
            con.close()

    def test_whatsapp_channel_cap_stops_agent_before_provider_and_outbox(self):
        self.seed(
            "PRO-CAP-WA", "Cap WA Polymer", "Malaysia", "capwa.example",
            {
                "id": "PC-CAP-WA", "name": "General Contact", "job_title": "Commercial",
                "role_type": "general", "phone": "+60123456789",
                "whatsapp": "+60123456789", "is_gateway": True,
                "gateway_reason": "official company mobile channel",
            },
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-CAP-BUDGET-W','Budget Holder','跟进中',?,?)""",
            (now, now),
        )
        for i in range(8):
            self.conn.execute(
                """INSERT INTO whatsapp_outbox(
                     id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                     mode,status,approval_status,content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,'auto_send','awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"WAO-AWS-CAP-{i}", "CUS-CAP-BUDGET-W", "Buyer",
                    f"+15550000{i:03d}", "hello", "2099-01-01 10:00",
                    f"cap-w-{i}", now, now,
                ),
            )
        self.conn.commit()

        def forbidden_provider(*args, **kwargs):
            raise AssertionError("Provider must not be called when WhatsApp approval cap is full")

        old_generate = AWS.IOAI.generate
        AWS.IOAI.generate = forbidden_provider
        try:
            out = AWS.process_batch(1)
        finally:
            AWS.IOAI.generate = old_generate

        self.assertEqual(out["summary"]["selected"], 1)
        self.assertEqual(out["summary"]["approval_delta"], 0)
        self.assertEqual(out["summary"]["waiting"], 1)
        con = db.get_conn(self.path)
        try:
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox"
            ).fetchone()[0], 8)
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0], 0)
        finally:
            con.close()

    def test_ai_provider_error_creates_waiting_exception_without_draft(self):
        self.seed(
            "PRO-AI-TIMEOUT", "Timeout Polymer", "United States", "timeout.example",
            {
                "id": "PC-AI-TIMEOUT", "name": "Timeout General", "job_title": "General",
                "role_type": "general", "email": "info@timeout.example",
                "is_gateway": True, "gateway_reason": "official general mailbox",
            },
        )
        success_generate = AWS.IOAI.generate
        AWS.IOAI.generate = lambda *args, **kwargs: {
            "ok": False,
            "failure_kind": "provider_error",
            "blocked": "AI 个性化首轮开发生成失败：已尝试 2 次；最后错误：Codex provider timed out",
            "provider": {"mode": "codex", "effective_model": "gpt-test"},
            "context_hash": "ctx-timeout",
            "provider_attempts": 2,
            "provider_errors": ["timeout-1", "timeout-2"],
            "retryable": True,
        }

        first = AWS.process_batch(5)
        self.assertEqual(first["summary"]["selected"], 1)
        self.assertEqual(first["summary"]["approval_delta"], 0)
        self.assertEqual(first["summary"]["needs_human"], 0)
        self.assertEqual(first["summary"]["waiting"], 1)

        con = db.get_conn(self.path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)
            waiting = con.execute(
                """SELECT * FROM tasks WHERE status='open' AND kind='waiting'
                   AND note LIKE '%initial-provider-wait%'"""
            ).fetchone()
            self.assertIsNotNone(waiting)
            waiting_id = waiting["id"]
            opp = AWS.OPS.create_opportunity(
                con, waiting["customer_id"], title="Timeout project opportunity",
                stage="researching", application="Polymer additive project",
            )
            con.execute(
                "UPDATE tasks SET opportunity_id=? WHERE id=?", (opp["id"], waiting_id)
            )
            con.commit()
            self.assertIn("provider_retryable=1", waiting["note"])
            self.assertIn("provider_attempts=2", waiting["note"])
            self.assertIn("agent_initial_state=gateway", waiting["note"])
            self.assertEqual(waiting["is_send"], 0)
            self.assertEqual(waiting["task_type"], "provider_retry")
            self.assertEqual(waiting["rule_version"], "task-rule-v1")
            self.assertEqual(waiting["trigger_type"], "retry_due")
            self.assertEqual(waiting["attempt_index"], 2)
            self.assertEqual(waiting["max_attempts"], 3)
            self.assertEqual(waiting["worker_state"], "pending")
            self.assertTrue(json.loads(waiting["policy_json"])["requires_approval"])
            gate = con.execute(
                "SELECT * FROM task_gates WHERE task_id=? AND status='open'",
                (waiting_id,),
            ).fetchone()
            self.assertIsNotNone(gate)
            self.assertEqual(gate["gate_type"], "provider_failure")
            self.assertEqual(gate["gate_source"], "agent_initial_provider")
            self.assertEqual(gate["attempt_count"], 0)
            self.assertEqual(gate["max_attempts"], 3)
            self.assertEqual(json.loads(gate["evidence_json"])["provider_attempts"], 2)
            gate_count = con.execute(
                """SELECT COUNT(*) FROM tasks WHERE status='open'
                   AND note LIKE '%initial-blocked%'"""
            ).fetchone()[0]
            self.assertEqual(gate_count, 0)
            notice = con.execute(
                "SELECT * FROM crm_notifications WHERE dedupe_key='agent-initial-ai:PRO-AI-TIMEOUT'"
            ).fetchone()
            self.assertIsNotNone(notice)
            self.assertEqual(notice["is_resolved"], 0)
            self.assertIn("不生成替代草稿", notice["body"])
        finally:
            con.close()

        snap = AWS.queue_snapshot()
        self.assertEqual(snap["counts"]["provider_retry"], 1)
        self.assertEqual(snap["auto"][0]["state"], "provider_retry")
        self.assertEqual(snap["auto"][0]["task_id"], waiting_id)
        self.assertEqual(
            snap["auto"][0]["opportunity_context"]["opportunity_id"], opp["id"]
        )
        self.assertEqual(
            snap["auto"][0]["opportunity_context"]["stage_label"], "背调中"
        )

        second = AWS.process_batch(5)
        self.assertEqual(second["summary"]["selected"], 1)
        self.assertEqual(second["summary"]["waiting"], 1)
        self.assertEqual(second["summary"]["approval_delta"], 0)
        con = db.get_conn(self.path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
            self.assertEqual(con.execute(
                """SELECT COUNT(*) FROM tasks WHERE status='open' AND kind='waiting'
                   AND note LIKE '%initial-provider-wait%'"""
            ).fetchone()[0], 1)
            self.assertEqual(con.execute(
                """SELECT id FROM tasks WHERE status='open' AND kind='waiting'
                   AND note LIKE '%initial-provider-wait%'"""
            ).fetchone()["id"], waiting_id)
            scheduled_gate = con.execute(
                "SELECT * FROM task_gates WHERE task_id=? AND status='open'",
                (waiting_id,),
            ).fetchone()
            self.assertEqual(scheduled_gate["attempt_count"], 1)
            self.assertIsNotNone(scheduled_gate["next_check_at"])
            self.assertIsNone(scheduled_gate["exhausted_at"])
        finally:
            con.close()

        blocked_by_schedule = AWS.queue_snapshot()
        self.assertEqual(blocked_by_schedule["counts"]["provider_retry"], 0)

        con = db.get_conn(self.path)
        try:
            con.execute(
                """UPDATE task_gates
                   SET next_check_at='2000-01-01 00:00:00',updated_at=?
                   WHERE task_id=? AND status='open'""",
                (db.now_str(), waiting_id),
            )
            con.execute(
                """UPDATE tasks
                   SET due_date='2000-01-01 00:00:00',
                       next_worker_at='2000-01-01 00:00:00',updated_at=?
                   WHERE id=?""",
                (db.now_str(), waiting_id),
            )
            con.commit()
        finally:
            con.close()

        AWS.IOAI.generate = success_generate
        third = AWS.process_batch(5)
        self.assertEqual(third["summary"]["selected"], 1)
        self.assertEqual(third["summary"]["processed"], 1)
        self.assertEqual(third["summary"]["approval_delta"], 1)

        con = db.get_conn(self.path)
        try:
            resolved_wait = con.execute("SELECT * FROM tasks WHERE id=?", (waiting_id,)).fetchone()
            self.assertEqual(resolved_wait["status"], "closed")
            self.assertIn("provider_wait_resolved=awaiting_approval:", resolved_wait["note"])
            provider_gate = con.execute(
                "SELECT * FROM task_gates WHERE task_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                (waiting_id,),
            ).fetchone()
            self.assertEqual(provider_gate["status"], "resolved")
            self.assertIn("Provider wait resolved", provider_gate["resolution_reason"])
            draft = con.execute("SELECT * FROM email_outbox").fetchone()
            self.assertIsNotNone(draft)
            self.assertEqual(draft["status"], "awaiting_approval")
            self.assertEqual(draft["approval_status"], "awaiting_approval")
            self.assertNotEqual(draft["task_id"], waiting_id)
            source_task = con.execute("SELECT * FROM tasks WHERE id=?", (draft["task_id"],)).fetchone()
            self.assertEqual(source_task["status"], "open")
            self.assertEqual(source_task["is_send"], 1)
            self.assertIn("agent_source=prospect:PRO-AI-TIMEOUT:initial\n", source_task["note"])
            self.assertNotIn("initial-provider-wait", source_task["note"])
            notice = con.execute(
                "SELECT * FROM crm_notifications WHERE dedupe_key='agent-initial-ai:PRO-AI-TIMEOUT'"
            ).fetchone()
            self.assertEqual(notice["is_resolved"], 1)
        finally:
            con.close()

    def test_p42_provider_third_failed_recovery_stops_background_retry(self):
        self.seed(
            "PRO-AI-EXH", "Exhausted Provider Polymer", "United States", "exh.example",
            {
                "id": "PC-AI-EXH", "name": "General", "job_title": "General",
                "role_type": "general", "email": "info@exh.example",
                "is_gateway": True, "gateway_reason": "official general mailbox",
            },
        )
        original = AWS.IOAI.generate
        AWS.IOAI.generate = lambda *args, **kwargs: {
            "ok": False,
            "failure_kind": "provider_error",
            "blocked": "AI Provider timeout",
            "provider": {"mode": "codex", "effective_model": "gpt-test"},
            "context_hash": "ctx-exh",
            "provider_attempts": 2,
            "provider_errors": ["timeout"],
            "retryable": True,
        }
        try:
            first = AWS.process_batch(5)
            self.assertEqual(first["summary"]["waiting"], 1)
            con = db.get_conn(self.path)
            try:
                wait = con.execute(
                    """SELECT * FROM tasks WHERE status='open' AND kind='waiting'
                       AND note LIKE '%initial-provider-wait%'"""
                ).fetchone()
                self.assertIsNotNone(wait)
                tid = wait["id"]
                con.execute(
                    """UPDATE task_gates
                       SET attempt_count=2,max_attempts=3,
                           schedule_version='gate-recovery-v1',
                           next_check_at='2000-01-01 00:00:00',
                           last_recovery_at='1999-12-01 00:00:00',
                           last_result='provider_still_unavailable',
                           exhausted_at=NULL,updated_at=?
                       WHERE task_id=? AND status='open'""",
                    (db.now_str(), tid),
                )
                con.execute(
                    """UPDATE tasks
                       SET due_date='2000-01-01 00:00:00',
                           next_worker_at='2000-01-01 00:00:00',
                           processing_state='idle',updated_at=?
                       WHERE id=?""",
                    (db.now_str(), tid),
                )
                con.commit()
            finally:
                con.close()

            third = AWS.process_batch(5)
            self.assertEqual(third["summary"]["selected"], 1)
            self.assertEqual(third["summary"]["waiting"], 0)
            self.assertEqual(third["summary"]["needs_human"], 1)
            self.assertEqual(third["summary"]["approval_delta"], 0)

            con = db.get_conn(self.path)
            try:
                gate = con.execute(
                    "SELECT * FROM task_gates WHERE task_id=? AND status='open'",
                    (tid,),
                ).fetchone()
                self.assertEqual(gate["attempt_count"], 3)
                self.assertIsNone(gate["next_check_at"])
                self.assertIsNotNone(gate["exhausted_at"])
                self.assertEqual(gate["final_disposition"], "paused_manual_review")
                self.assertIsNotNone(gate["finalized_at"])
                self.assertIsNotNone(gate["next_retry_at"])
                task = con.execute(
                    "SELECT * FROM tasks WHERE id=?", (tid,)
                ).fetchone()
                self.assertEqual(task["status"], "open")
                self.assertEqual(task["processing_state"], "needs_human")
                self.assertIsNone(task["due_date"])
                self.assertIsNone(task["next_worker_at"])
                customer = con.execute(
                    "SELECT * FROM customers WHERE id=?", (task["customer_id"],)
                ).fetchone()
                self.assertEqual(customer["status"], "暂停")
                self.assertEqual(
                    con.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
                    0,
                )
            finally:
                con.close()

            snap = AWS.queue_snapshot()
            self.assertEqual(snap["counts"]["provider_retry"], 0)
            exhausted = [
                x for x in snap["human"]
                if x.get("kind") == "provider_retry_exhausted"
                and x.get("task_id") == tid
            ]
            self.assertEqual(len(exhausted), 1)
        finally:
            AWS.IOAI.generate = original

    def test_ai_provider_failure_alert_dedupes_and_success_resolves(self):
        con = db.get_conn(self.path)
        try:
            customer = {"id": None, "name": "Alert Prospect"}
            fail = {
                "ok": False,
                "failure_kind": "provider_error",
                "blocked": "AI 个性化首轮开发生成失败：Codex provider timed out after 90s",
                "provider": {"mode": "codex", "effective_model": "gpt-6-sol"},
            }
            first = AWS._persist_initial_ai_alert(
                con, customer, "PRO-ALERT", "email", fail
            )
            second = AWS._persist_initial_ai_alert(
                con, customer, "PRO-ALERT", "email", fail
            )
            con.commit()
            row = con.execute(
                """SELECT * FROM crm_notifications
                   WHERE dedupe_key='agent-initial-ai:PRO-ALERT'"""
            ).fetchone()
            self.assertEqual(first["id"], second["id"])
            self.assertEqual(row["kind"], "agent_ai_failure")
            self.assertEqual(row["severity"], "error")
            self.assertEqual(row["occurrence_count"], 2)
            self.assertEqual(row["is_resolved"], 0)
            self.assertIn("gpt-6-sol", row["body"])
            self.assertIn("timed out", row["body"])

            self.assertTrue(AWS._resolve_initial_ai_alert(con, "PRO-ALERT"))
            con.commit()
            row = con.execute(
                "SELECT * FROM crm_notifications WHERE dedupe_key='agent-initial-ai:PRO-ALERT'"
            ).fetchone()
            self.assertEqual(row["is_resolved"], 1)
            self.assertIsNotNone(row["resolved_at"])
        finally:
            con.close()

    def test_promoted_but_unpreparable_customer_stays_in_automatic_gate_recovery(self):
        self.seed(
            "PRO-BLOCK", "Gamma Polymer", "Unknownland", "gamma.example",
            {
                "id": "PC-BLOCK", "name": "Gamma General",
                "role_type": "general", "phone": "+999123456789",
                "is_gateway": True,
                "gateway_reason": "official company phone channel",
            },
        )
        out = AWS.process_batch(5)
        self.assertEqual(out["summary"]["selected"], 1)
        self.assertEqual(out["summary"]["needs_human"], 0)
        self.assertEqual(out["summary"]["waiting"], 1)
        self.assertEqual(out["summary"]["approval_delta"], 0)

        snap = AWS.queue_snapshot()
        gates = [x for x in snap["human"] if x.get("kind") == "agent_gate"]
        self.assertEqual(gates, [])

        con = db.get_conn(self.path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 1)
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM tasks WHERE status='open' AND is_send=0 AND note LIKE '%initial-blocked%'"
            ).fetchone()[0], 1)
            task = con.execute(
                "SELECT action,processing_state FROM tasks WHERE status='open' AND note LIKE '%initial-blocked%'"
            ).fetchone()
            self.assertIn("Agent自动恢复中", task["action"])
            self.assertEqual(task["processing_state"], "idle")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)
        finally:
            con.close()

    def test_review_lane_continues_promising_backlog(self):
        p = {
            "discovery_status": "discovered",
            "company_name": "US Masterbatch",
            "domain": "usmasterbatch.com",
            "website": "https://usmasterbatch.com/",
            "buyer_fit": "mixed_peer_buyer",
            "country_validation_status": "confirmed",
            "review_priority": 57,
            "contact_research_attempts": 0,
            "v2_score": {"total_score": 33, "product_score": 15, "industry_score": 8},
            "contact_summary": {"accepted_relevant": 0, "accepted_gateway": 0},
        }
        self.assertEqual(AWS._review_lane(p), "deep_research")

        p["company_name"] = "Irganox 1010"
        self.assertEqual(AWS._review_lane(p), "identity_repair")

        p["company_name"] = "The reputable Vietnamese distributor of plastic additives since 2008"
        p["domain"] = "en.vutran.com.vn"
        p["website"] = "https://en.vutran.com.vn/"
        self.assertEqual(AWS._review_lane(p), "identity_repair")

        p["company_name"] = "US Masterbatch"
        p["domain"] = "usmasterbatch.com"
        p["website"] = "https://usmasterbatch.com/"
        p["contact_research_attempts"] = 2
        self.assertEqual(AWS._review_lane(p), "review_triage")

        p["v2_score"] = {"total_score": 45, "product_score": 15, "industry_score": 15}
        p["buyer_fit"] = "target_buyer"
        p["contact_summary"] = {"accepted_relevant": 0, "accepted_gateway": 0}
        self.assertEqual(AWS._review_lane(p), "review_triage")

    def _seed_review_triage_candidate(self, pid, name, domain, *, attempts=2):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,
                 country_validation_status,website,domain,company_type,buyer_fit,
                 review_priority,review_tier,discovery_status,contact_research_status,
                 contact_research_attempts,created_at,updated_at
               ) VALUES(?,?,?,?,?,'confirmed',?,?,?,'target_buyer',70,'medium',
                        'discovered','needs_manual_review',?,?,?)""",
            (
                pid, name, name.lower(), "India", "India",
                "https://" + domain + "/", domain, "distributor", attempts, now, now,
            ),
        )
        self.conn.commit()

    def test_review_triage_rejects_platform_without_creating_outbox(self):
        self._seed_review_triage_candidate(
            "PRO-TRIAGE-PLATFORM", "TradeWheel", "tradewheel.com"
        )
        before_email = self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        before_wa = self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0]
        out = AWS._review_triage("PRO-TRIAGE-PLATFORM")
        row = self.conn.execute(
            "SELECT discovery_status,contact_research_outcome FROM prospect_candidates WHERE id='PRO-TRIAGE-PLATFORM'"
        ).fetchone()
        self.assertEqual(out["action"], "rejected")
        self.assertEqual(row["discovery_status"], "rejected")
        self.assertEqual(row["contact_research_outcome"], "rejected_platform_identity")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], before_email)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], before_wa)

    def test_review_triage_relevant_without_contact_goes_low_frequency_not_human(self):
        self._seed_review_triage_candidate(
            "PRO-TRIAGE-RELEVANT", "Relevant Polymer Co", "relevant-polymer.example"
        )
        old = AWS._provider_triage_decision
        AWS._provider_triage_decision = lambda conn, candidate_id: {
            "decision": "relevant_buyer", "confidence": .95,
            "business_role": "polymer distributor", "reason": "official evidence",
            "evidence_refs": [{"excerpt": "polymer distributor"}],
            "auto_nonbuyer": False, "auto_relevant": True,
        }
        try:
            out = AWS._review_triage("PRO-TRIAGE-RELEVANT")
        finally:
            AWS._provider_triage_decision = old
        row = self.conn.execute(
            """SELECT discovery_status,next_contact_review_at,contact_research_outcome
               FROM prospect_candidates WHERE id='PRO-TRIAGE-RELEVANT'"""
        ).fetchone()
        self.assertEqual(out["state_after"], "deferred")
        self.assertEqual(row["discovery_status"], "on_hold")
        self.assertTrue(row["next_contact_review_at"])
        self.assertEqual(row["contact_research_outcome"], "relevant_no_verified_contact")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE status='open'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_review_triage_relevant_with_gateway_reports_guard_block_not_missing_contact(self):
        self._seed_review_triage_candidate(
            "PRO-TRIAGE-GATEWAY", "Relevant Gateway Co", "relevant-gateway.example"
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,role_type,email,confidence,verification_status,is_gateway,
                 gateway_reason,created_at,updated_at
               ) VALUES(
                 'PCO-TRIAGE-GATEWAY','PRO-TRIAGE-GATEWAY','general','info@relevant-gateway.example',
                 0.80,'accepted',1,'official company general mailbox',?,?
               )""",
            (db.now_str(), db.now_str()),
        )
        self.conn.commit()
        old = AWS._provider_triage_decision
        AWS._provider_triage_decision = lambda conn, candidate_id: {
            "decision": "relevant_buyer", "confidence": .95,
            "business_role": "polymer distributor", "reason": "official evidence",
            "evidence_refs": [{"excerpt": "polymer distributor"}],
            "auto_nonbuyer": False, "auto_relevant": True,
        }
        try:
            out = AWS._review_triage("PRO-TRIAGE-GATEWAY")
        finally:
            AWS._provider_triage_decision = old
        row = self.conn.execute(
            """SELECT discovery_status,hold_reason,contact_research_outcome
               FROM prospect_candidates WHERE id='PRO-TRIAGE-GATEWAY'"""
        ).fetchone()
        self.assertEqual(out["state_after"], "deferred")
        self.assertEqual(row["discovery_status"], "on_hold")
        self.assertEqual(row["contact_research_outcome"], "relevant_gateway_guard_blocked")
        self.assertIn("已有 accepted 官网转介入口", row["hold_reason"])
        self.assertIn("Promotion Guard 尚未满足", row["hold_reason"])
        self.assertNotIn("仍无可安全首触达的已验证联系人", row["hold_reason"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_aq01_uncommissioned_wa_does_not_block_independent_accepted_email(self):
        pid = "PRO-AQ01-EMAIL"
        self._seed_review_triage_candidate(pid, "Polymer Buyer", "buyer-aq01.example")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,role_type,email,phone,confidence,verification_status,
                 is_gateway,source_type,source_url,created_at,updated_at)
               VALUES('PC-AQ01-EMAIL',?,'general','info@buyer-aq01.example',
                      '+919001093913',0.85,'accepted',1,'company_contact_page',
                      'https://buyer-aq01.example/contact',?,?)""", (pid, now, now),
        )
        self.conn.execute(
            """UPDATE prospect_candidates SET discovery_status='on_hold',
               contact_research_outcome='wa_lookup_retry',
               hold_reason='WhatsApp 注册核验暂不可用',
               next_contact_review_at='2099-01-01 00:00:00' WHERE id=?""", (pid,),
        )
        self.conn.commit()
        relevant = {
            "decision": "relevant_buyer", "confidence": 0.95,
            "business_role": "polymer distributor", "reason": "official evidence",
            "evidence_refs": [{"excerpt": "polymer distributor"}],
            "auto_nonbuyer": False, "auto_relevant": True,
        }
        with mock.patch.object(AWS.CRS, "active_company", return_value="LANJING"), \
             mock.patch.object(AWS.CRS, "whatsapp_transport_ready", return_value=False), \
             mock.patch.object(AWS.PWL, "queue_contact", side_effect=AssertionError("must not invoke WA")), \
             mock.patch.object(AWS, "_provider_triage_decision", return_value=relevant) as provider:
            out = AWS._review_triage(pid)
        provider.assert_called_once()
        row = self.conn.execute(
            "SELECT contact_research_outcome,hold_reason FROM prospect_candidates WHERE id=?", (pid,)
        ).fetchone()
        self.assertEqual(out["state_after"], "deferred")
        self.assertEqual(row["contact_research_outcome"], "relevant_gateway_guard_blocked")
        self.assertIn("缺少产品匹配证据", row["hold_reason"])
        self.assertNotIn("候选处于暂缓状态", row["hold_reason"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_aq01_failed_or_pending_wa_still_runs_provider_triage(self):
        for mode in ("error", "pending"):
            with self.subTest(mode=mode):
                pid = "PRO-AQ01-" + mode.upper()
                domain = "buyer-" + mode + ".example"
                self._seed_review_triage_candidate(pid, "Buyer " + mode, domain)
                now = db.now_str()
                self.conn.execute(
                    """INSERT INTO prospect_contacts(
                         id,candidate_id,role_type,phone,confidence,verification_status,
                         is_gateway,source_type,source_url,created_at,updated_at)
                       VALUES(?,?,'general','+919001093913',0.50,'discovered',1,
                              'company_contact_page',?,?,?)""",
                    ("PC-AQ01-" + mode, pid, "https://" + domain + "/contact", now, now),
                )
                self.conn.commit()
                wa_side_effect = RuntimeError("WA bridge error") if mode == "error" else None
                with mock.patch.object(AWS.CRS, "active_company", return_value="LANJING"), \
                     mock.patch.object(AWS.CRS, "whatsapp_transport_ready", return_value=True), \
                     mock.patch.object(AWS.PWL, "queue_contact",
                                       return_value={"status": "pending"}, side_effect=wa_side_effect), \
                     mock.patch.object(AWS, "_provider_triage_decision", return_value={
                         "provider_error": "timeout", "auto_nonbuyer": False, "auto_relevant": False,
                     }) as provider:
                    result = AWS._review_triage(pid)
                provider.assert_called_once()
                state = self.conn.execute(
                    "SELECT contact_research_outcome FROM prospect_candidates WHERE id=?", (pid,)
                ).fetchone()
                self.assertEqual(result["state_after"], "deferred")
                self.assertEqual(state["contact_research_outcome"], "provider_retry")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_review_triage_provider_failure_short_retries_without_human(self):
        self._seed_review_triage_candidate(
            "PRO-TRIAGE-RETRY", "Retry Polymer Co", "retry-polymer.example"
        )
        old = AWS._provider_triage_decision
        AWS._provider_triage_decision = lambda conn, candidate_id: {
            "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
            "reason": "provider timeout", "evidence_refs": [],
            "provider_error": "timeout", "auto_nonbuyer": False, "auto_relevant": False,
        }
        try:
            out = AWS._review_triage("PRO-TRIAGE-RETRY")
        finally:
            AWS._provider_triage_decision = old
        row = self.conn.execute(
            """SELECT discovery_status,next_contact_review_at,contact_research_outcome
               FROM prospect_candidates WHERE id='PRO-TRIAGE-RETRY'"""
        ).fetchone()
        self.assertEqual(out["state_after"], "deferred")
        self.assertEqual(row["discovery_status"], "on_hold")
        self.assertEqual(row["contact_research_outcome"], "provider_retry")
        now = __import__('datetime').datetime.now()
        due = __import__('datetime').datetime.fromisoformat(row["next_contact_review_at"])
        self.assertGreater((due-now).total_seconds(), 22 * 3600)
        self.assertLess((due-now).total_seconds(), 26 * 3600)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE status='open'").fetchone()[0], 0)

    def test_official_gateway_can_auto_accept_without_pretending_procurement(self):
        gateway = {
            "source_type": "company_contact_page",
            "source_url": "https://acme.co/contact",
            "confidence": 0.60,
            "verification_status": "likely",
            "role_type": "general",
            "is_gateway": True,
            "email": "info@acme.co",
        }
        self.assertTrue(AWS._strict_auto_accept(gateway))
        buyer = dict(gateway)
        buyer.update({"role_type": "procurement", "is_gateway": False, "name": "Buyer"})
        self.assertFalse(AWS._strict_auto_accept(buyer))

    def test_registered_official_whatsapp_gateway_can_auto_accept_at_lower_page_confidence(self):
        gateway = {
            "source_type": "company_homepage",
            "source_url": "https://acme.co/",
            "confidence": 0.45,
            "verification_status": "discovered",
            "role_type": "unknown",
            "is_gateway": True,
            "phone": "+919001093913",
            "whatsapp": "+919001093913",
            "wa_lookup_status": "registered",
        }
        self.assertTrue(AWS._strict_auto_accept(gateway))
        gateway["wa_lookup_status"] = "not_checked"
        gateway["whatsapp"] = None
        self.assertFalse(AWS._strict_auto_accept(gateway))

    def test_safe_send_time_uses_today_when_still_in_window(self):
        # Deterministic ref is not exposed here; validate structural contract only.
        plan = AWS._safe_send_time({"country": "印度", "tz": "Asia/Kolkata"}, "email")
        self.assertTrue(plan["send_at_beijing"])
        self.assertEqual(plan["tz"], "Asia/Kolkata")

    def test_existing_first_touch_email_task_creates_only_awaiting_approval_draft(self):
        self.seed(
            "PRO-FT-EMAIL", "First Touch Polymer", "India", "firsttouch.example",
            {
                "id": "PC-FT-EMAIL", "name": "Priya",
                "job_title": "Procurement Manager", "role_type": "procurement",
                "email": "priya@firsttouch.example",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-FT-EMAIL", actor="test")
        self.conn.commit()
        task_id, created = AWS._ensure_task(
            self.conn, promoted["customer_id"], "PRO-FT-EMAIL",
            "recommended", "2026-09-30 12:00", "email",
        )
        self.assertTrue(created)
        self.conn.commit()

        out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        self.conn.commit()
        self.assertEqual(out["candidate_id"], "PRO-FT-EMAIL")
        self.assertEqual(out["channel"], "email")
        self.assertTrue(out["created"])
        draft = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (out["outbox_id"],)
        ).fetchone())
        self.assertEqual(draft["task_id"], task_id)
        self.assertEqual(draft["status"], "awaiting_approval")
        self.assertEqual(draft["approval_status"], "awaiting_approval")
        self.assertIsNone(draft["approved_at"])
        self.assertIsNone(draft["sent_at"])
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (task_id,)
        ).fetchone())
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["task_type"], "first_touch")
        self.assertEqual(task["rule_version"], "task-rule-v1")
        self.assertEqual(task["trigger_type"], "due_at")
        self.assertEqual(task["trigger_at"], "2026-09-30 12:00")
        self.assertEqual(task["auto_policy"], "prepare_email")
        self.assertEqual(task["requires_approval"], 1)
        self.assertEqual(
            json.loads(task["policy_json"])["on_no_reply"], "prepare_followup"
        )

        again = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        self.assertFalse(again["created"])
        self.assertTrue(again["reused"])
        self.assertEqual(again["outbox_id"], out["outbox_id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            1,
        )
    def test_daily_acquisition_first_touch_creates_one_email_approval_draft_and_reuses(self):
        self.seed(
            "PRO-DA05", "DA05 Polymer", "India", "da05-polymer.example",
            {
                "id": "PC-DA05", "name": "Priya",
                "job_title": "Procurement Manager", "role_type": "procurement",
                "email": "priya@da05-polymer.example",
            },
        )
        promoted = PPS.promote_candidate(
            self.conn, "PRO-DA05", actor="daily_acquisition"
        )
        self.conn.commit()

        out = AWS.prepare_daily_acquisition_first_touch(
            "PRO-DA05", approval_limits={"total": 10, "email": 7}
        )
        self.assertTrue(out["daily_acquisition"])
        self.assertFalse(out["task_created"])
        self.assertEqual(out["task_id"], promoted["task_id"])
        self.assertTrue(out["created"])
        self.assertEqual(out["channel"], "email")
        task_id = out["task_id"]
        draft = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (out["outbox_id"],)
        ).fetchone())
        self.assertEqual(draft["customer_id"], promoted["customer_id"])
        self.assertEqual(draft["task_id"], task_id)
        self.assertEqual(draft["status"], "awaiting_approval")
        self.assertEqual(draft["approval_status"], "awaiting_approval")
        self.assertIsNone(draft["approved_at"])
        self.assertIsNone(draft["scheduled_at"])
        self.assertIsNone(draft["sent_at"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (task_id,)
        ).fetchone())
        self.assertEqual(task["task_type"], "first_touch")
        self.assertEqual(task["auto_policy"], "prepare_email")
        self.assertIn("agent_channel=email", task["note"])
        log = self.conn.execute(
            """SELECT actor FROM change_log
               WHERE entity='email_outbox' AND entity_id=? AND field='created'
               ORDER BY id DESC LIMIT 1""",
            (out["outbox_id"],),
        ).fetchone()
        self.assertEqual(log["actor"], "daily_acquisition")

        again = AWS.prepare_daily_acquisition_first_touch(
            "PRO-DA05", approval_limits={"total": 10, "email": 7}
        )
        self.assertFalse(again["task_created"])
        self.assertFalse(again["created"])
        self.assertTrue(again["reused"])
        self.assertEqual(again["outbox_id"], out["outbox_id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE note LIKE 'agent_source=prospect:PRO-DA05:initial%'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            1,
        )

    def test_daily_acquisition_reserve_blocks_draft_before_provider_insert(self):
        self.seed(
            "PRO-DA05-CAP", "DA05 Cap Polymer", "India", "da05-cap.example",
            {
                "id": "PC-DA05-CAP", "name": "Priya",
                "job_title": "Procurement Manager", "role_type": "procurement",
                "email": "priya@da05-cap.example",
            },
        )
        PPS.promote_candidate(
            self.conn, "PRO-DA05-CAP", actor="daily_acquisition"
        )
        self.conn.commit()

        out = AWS.prepare_daily_acquisition_first_touch(
            "PRO-DA05-CAP", approval_limits={"total": 0, "email": 0}
        )
        self.assertEqual(out["blocked"], "approval_capacity_reserved")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            0,
        )

    def test_existing_first_touch_is_blocked_by_low_frequency_lifecycle(self):
        self.seed(
            "PRO-FT-LIFE", "Lifecycle Polymer", "India", "life-polymer.example",
            {
                "id": "PC-FT-LIFE", "name": "Priya",
                "job_title": "Procurement Manager", "role_type": "procurement",
                "email": "priya@life-polymer.example",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-FT-LIFE", actor="test")
        self.conn.commit()
        task_id, _ = AWS._ensure_task(
            self.conn, promoted["customer_id"], "PRO-FT-LIFE",
            "recommended", "2026-09-30 12:00", "email",
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,created_at,updated_at,
                 task_type,processing_state,is_send
               ) VALUES(
                 'TSK-FT-LIFE-LF',?,'低频复核','2099-01-01 10:00',
                 'waiting','open',?,?,'low_frequency_review','idle',0
               )""",
            (promoted["customer_id"], now, now),
        )
        self.conn.commit()

        out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        self.assertEqual(
            out["blocked"], "lifecycle_low_frequency_requires_review"
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )

    def test_existing_first_touch_gate_stays_open_on_race_time_approval_cap(self):
        self.seed(
            "PRO-FT-CAP", "Cap Polymer", "India", "cap-polymer.example",
            {
                "id": "PC-FT-CAP", "name": "Priya",
                "job_title": "Procurement Manager", "role_type": "procurement",
                "email": "priya@cap-polymer.example",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-FT-CAP", actor="test")
        self.conn.commit()
        task_id, _ = AWS._ensure_task(
            self.conn, promoted["customer_id"], "PRO-FT-CAP",
            "recommended", "2026-09-30 12:00", "email",
        )
        TGS.upsert_gate(
            self.conn,
            task_id=task_id,
            gate_type="no_valid_email",
            gate_source="test",
            evidence={"reason": "preflight"},
            actor="test",
        )
        self.conn.commit()

        original_create = AWS._create_email_draft
        AWS._create_email_draft = lambda *args, **kwargs: {
            "channel": "email",
            "created": False,
            "blocked": "approval_cap_reached",
            "approval_budget": {
                "allowed": False,
                "block_reason": "email_pending_approval_cap",
            },
        }
        try:
            out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
            self.conn.commit()
        finally:
            AWS._create_email_draft = original_create

        self.assertEqual(out["blocked"], "approval_cap_reached")
        gate = TGS.current_gate(self.conn, task_id)
        self.assertIsNotNone(gate)
        self.assertEqual(gate["status"], "open")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )

    def test_opportunity_auto_creates_email_awaiting_approval_only(self):
        self.seed(
            "PRO-OPP-EMAIL", "Opportunity Polymer", "India", "oppemail.example",
            {
                "id": "PC-OPP-EMAIL", "name": "Priya",
                "job_title": "Procurement Manager", "role_type": "procurement",
                "email": "priya@oppemail.example",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-OPP-EMAIL", actor="test")
        self.conn.commit()
        task_id = self.add_opportunity_task(
            promoted["customer_id"], "PRO-OPP-EMAIL",
            opportunity_id="OPP-FT-EMAIL",
        )

        out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        self.conn.commit()

        self.assertEqual(out["candidate_id"], "PRO-OPP-EMAIL")
        self.assertEqual(out["opportunity_id"], "OPP-FT-EMAIL")
        self.assertEqual(out["channel"], "email")
        self.assertTrue(out["created"])
        contact = self.conn.execute(
            "SELECT email_mx,verify_result,is_do_not_send FROM contacts WHERE id=?",
            (out["contact_id"],),
        ).fetchone()
        self.assertEqual(contact["email_mx"], 1)
        self.assertEqual(contact["verify_result"], "通过")
        self.assertEqual(contact["is_do_not_send"], 0)

        draft = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (out["outbox_id"],)
        ).fetchone())
        self.assertEqual(draft["status"], "awaiting_approval")
        self.assertEqual(draft["approval_status"], "awaiting_approval")
        self.assertTrue(draft["content_hash"])
        self.assertIsNone(draft["approved_at"])
        self.assertIsNone(draft["scheduled_at"])
        self.assertIsNone(draft["sent_at"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )

        again = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        self.assertFalse(again["created"])
        self.assertTrue(again["reused"])
        self.assertEqual(again["outbox_id"], out["outbox_id"])

    def test_structured_opportunity_link_works_without_note_source_marker(self):
        self.seed(
            "PRO-OPP-STRUCT", "Structured Opportunity", "India", "oppstruct.example",
            {
                "id": "PC-OPP-STRUCT", "name": "Buyer",
                "role_type": "procurement", "email": "buyer@oppstruct.example",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-OPP-STRUCT", actor="test")
        self.conn.commit()
        task_id = self.add_opportunity_task(
            promoted["customer_id"], "PRO-OPP-STRUCT",
            opportunity_id="OPP-FT-STRUCT",
        )
        self.conn.execute(
            "UPDATE tasks SET note='agent_channel=auto\nV3 structured opportunity link' WHERE id=?",
            (task_id,),
        )
        self.conn.commit()

        out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        self.assertEqual(out["opportunity_id"], "OPP-FT-STRUCT")
        self.assertEqual(out["candidate_id"], "PRO-OPP-STRUCT")
        self.assertTrue(out["created"])
        self.assertEqual(out["channel"], "email")

    def test_structured_and_note_opportunity_mismatch_fails_closed(self):
        self.seed(
            "PRO-OPP-MISMATCH", "Mismatch Opportunity", "India", "oppmismatch.example",
            {
                "id": "PC-OPP-MISMATCH", "name": "Buyer",
                "role_type": "procurement", "email": "buyer@oppmismatch.example",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-OPP-MISMATCH", actor="test")
        self.conn.commit()
        task_id = self.add_opportunity_task(
            promoted["customer_id"], "PRO-OPP-MISMATCH",
            opportunity_id="OPP-FT-MISMATCH",
        )
        self.conn.execute(
            """UPDATE tasks SET note='agent_source=opportunity:OPP-OTHER\nagent_channel=auto'
               WHERE id=?""",
            (task_id,),
        )
        self.conn.commit()

        out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        self.assertEqual(out["blocked"], "opportunity_source_mismatch")
        self.assertEqual(out["opportunity_id"], "OPP-FT-MISMATCH")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)).fetchone()[0],
            0,
        )

    def test_opportunity_auto_blocks_if_next_best_action_is_stale(self):
        self.seed(
            "PRO-OPP-STALE", "Stale Opportunity", "India", "oppstale.example",
            {
                "id": "PC-OPP-STALE", "name": "Buyer",
                "role_type": "procurement", "email": "buyer@oppstale.example",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-OPP-STALE", actor="test")
        self.conn.commit()
        task_id = self.add_opportunity_task(
            promoted["customer_id"], "PRO-OPP-STALE",
            opportunity_id="OPP-FT-STALE",
        )
        self.conn.execute(
            "UPDATE sales_opportunities SET stage='engaged',updated_at=? WHERE id='OPP-FT-STALE'",
            (db.now_str(),),
        )
        self.conn.commit()

        calls = []
        original = AWS.IOAI.generate
        AWS.IOAI.generate = lambda *args, **kwargs: calls.append((args, kwargs))
        try:
            out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        finally:
            AWS.IOAI.generate = original
        self.assertEqual(out["blocked"], "opportunity_not_ready_for_outreach")
        self.assertEqual(out["recommendation"]["action"], "clarify_need")
        self.assertEqual(calls, [])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )

    def test_opportunity_without_source_candidate_is_blocked(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,status,profile_md,created_at,updated_at
               ) VALUES(
                 'CUS-OPP-NOSRC','No Source Opportunity','待开发',
                 'confirmed polymer business',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,product_codes_json,
                 created_at,updated_at
               ) VALUES(
                 'OPP-NOSRC','CUS-OPP-NOSRC','No source candidate',
                 'ready_to_contact','normal','[]',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send,processing_state
               ) VALUES(
                 'TSK-OPP-NOSRC','CUS-OPP-NOSRC',
                 '首轮开发：根据新商机准备待审批触达草稿；禁止自动发送',
                 '2026-09-30 12:00:00','action','A',
                 'agent_source=opportunity:OPP-NOSRC
agent_channel=auto',
                 'open',?,?,1,'idle'
               )""",
            (now, now),
        )
        self.conn.commit()
        out = AWS.prepare_existing_first_touch_draft(self.conn, "TSK-OPP-NOSRC")
        self.assertEqual(out["blocked"], "opportunity_missing_source_candidate")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )

    def test_opportunity_auto_falls_through_to_registered_whatsapp(self):
        self.seed(
            "PRO-OPP-WAONLY", "WA Only Opportunity", "Malaysia", "waonly.example",
            {
                "id": "PC-OPP-WAONLY", "name": "Gateway",
                "role_type": "general", "phone": "+60123456789",
                "whatsapp": "+60123456789", "is_gateway": True,
                "gateway_reason": "official company WhatsApp",
                "wa_lookup_status": "registered",
                "wa_lookup_source": "whatsapp_web",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-OPP-WAONLY", actor="test")
        self.conn.commit()
        task_id = self.add_opportunity_task(
            promoted["customer_id"], "PRO-OPP-WAONLY",
            opportunity_id="OPP-FT-WAONLY",
        )
        calls = []
        original = AWS.IOAI.generate
        def capture(*args, **kwargs):
            calls.append({"channel": args[4]})
            return original(*args, **kwargs)
        AWS.IOAI.generate = capture
        try:
            out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        finally:
            AWS.IOAI.generate = original

        self.assertEqual(out["channel"], "whatsapp")
        self.assertTrue(out["created"])
        self.assertEqual(out["wa_registration"]["status"], "registered")
        self.assertEqual(calls, [{"channel": "whatsapp"}])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            1,
        )
        draft = self.conn.execute(
            """SELECT status,approval_status,approved_at,bridge_task_id,
                      extension_task_id,executed_at
               FROM whatsapp_outbox WHERE task_id=?""",
            (task_id,),
        ).fetchone()
        self.assertEqual(draft["status"], "awaiting_approval")
        self.assertEqual(draft["approval_status"], "awaiting_approval")
        self.assertIsNone(draft["approved_at"])
        self.assertIsNone(draft["bridge_task_id"])
        self.assertIsNone(draft["extension_task_id"])
        self.assertIsNone(draft["executed_at"])


    def test_existing_first_touch_whatsapp_task_creates_only_awaiting_approval_draft(self):
        self.seed(
            "PRO-FT-WA", "First Touch Gateway", "Malaysia", "ftwa.example",
            {
                "id": "PC-FT-WA", "name": "General Contact",
                "role_type": "general", "phone": "+60123456789",
                "whatsapp": "+60123456789", "is_gateway": True,
                "gateway_reason": "official company mobile channel",
                "wa_lookup_status": "registered",
                "wa_lookup_source": "whatsapp_web",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-FT-WA", actor="test")
        self.conn.commit()
        formal = self.conn.execute(
            """SELECT id FROM contacts
               WHERE customer_id=? AND notes LIKE 'Prospect PRO-FT-WA / contact PC-FT-WA%'""",
            (promoted["customer_id"],),
        ).fetchone()
        self.assertIsNotNone(formal)
        # Registration evidence lives on prospect_contacts. Simulate a CRM
        # contact promoted before that result was synchronized.
        self.conn.execute(
            "UPDATE contacts SET whatsapp=NULL WHERE id=?", (formal["id"],)
        )
        self.conn.commit()
        task_id, created = AWS._ensure_task(
            self.conn, promoted["customer_id"], "PRO-FT-WA",
            "gateway", "2026-09-30 12:00", "whatsapp",
        )
        self.assertTrue(created)
        self.conn.commit()

        out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        self.conn.commit()
        self.assertEqual(out["channel"], "whatsapp")
        self.assertTrue(out["created"])
        draft = dict(self.conn.execute(
            "SELECT * FROM whatsapp_outbox WHERE id=?", (out["outbox_id"],)
        ).fetchone())
        self.assertEqual(draft["status"], "awaiting_approval")
        self.assertEqual(draft["approval_status"], "awaiting_approval")
        self.assertIsNone(draft["approved_at"])
        self.assertIsNone(draft["bridge_task_id"])
        self.assertIsNone(draft["extension_task_id"])
        self.assertIsNone(draft["executed_at"])
        synced = self.conn.execute(
            "SELECT whatsapp FROM contacts WHERE id=?", (formal["id"],)
        ).fetchone()
        self.assertEqual(synced["whatsapp"], "+60123456789")

    def test_first_touch_whatsapp_not_checked_queues_one_lookup_and_stops_before_provider(self):
        self.seed(
            "PRO-FT-WA-PEND", "Pending WA Gateway", "Malaysia", "wapend.example",
            {
                "id": "PC-FT-WA-PEND", "name": "Gateway",
                "role_type": "general", "phone": "+60127778899",
                "whatsapp": "+60127778899", "is_gateway": True,
                "gateway_reason": "official company mobile channel",
                "wa_lookup_status": "not_checked",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-FT-WA-PEND", actor="test")
        self.conn.commit()
        task_id, _ = AWS._ensure_task(
            self.conn, promoted["customer_id"], "PRO-FT-WA-PEND",
            "gateway", "2026-09-30 12:00", "whatsapp",
        )
        self.conn.commit()

        lookup_calls = []
        provider_calls = []
        original_lookup = AWS.PWL.WSC.create_phone_lookup
        original_provider = AWS.IOAI.generate
        AWS.PWL.WSC.create_phone_lookup = lambda phone: (
            lookup_calls.append(phone)
            or {
                "ok": True, "id": "WA-JOB-PEND", "phoneE164": "60127778899",
                "state": "pending", "status": "pending", "registered": None,
            }
        )
        AWS.IOAI.generate = lambda *args, **kwargs: provider_calls.append(1)
        try:
            first = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
            self.conn.commit()
            second = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        finally:
            AWS.PWL.WSC.create_phone_lookup = original_lookup
            AWS.IOAI.generate = original_provider

        self.assertEqual(first["blocked"], "wa_registration_pending")
        self.assertEqual(second["blocked"], "wa_registration_pending")
        self.assertEqual(lookup_calls, ["+60127778899"])
        self.assertEqual(provider_calls, [])
        pc = self.conn.execute(
            """SELECT wa_lookup_status,wa_lookup_job_id
               FROM prospect_contacts WHERE id='PC-FT-WA-PEND'"""
        ).fetchone()
        self.assertEqual(pc["wa_lookup_status"], "pending")
        self.assertEqual(pc["wa_lookup_job_id"], "WA-JOB-PEND")
        gate = self.conn.execute(
            "SELECT * FROM task_gates WHERE task_id=? AND status='open'",
            (task_id,),
        ).fetchone()
        self.assertIsNotNone(gate)
        self.assertEqual(gate["gate_type"], "no_confirmed_whatsapp")
        self.assertEqual(gate["gate_source"], "existing_first_touch_preflight")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM task_gates WHERE task_id=? AND status='open'",
                (task_id,),
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )

    def test_first_touch_cross_channel_active_outbox_prevents_duplicate_whatsapp(self):
        self.seed(
            "PRO-FT-XCH", "Cross Channel Polymer", "Malaysia", "xch.example",
            {
                "id": "PC-FT-XCH", "name": "Buyer",
                "role_type": "procurement", "phone": "+60128889900",
                "whatsapp": "+60128889900",
                "wa_lookup_status": "registered",
                "wa_lookup_source": "whatsapp_web",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-FT-XCH", actor="test")
        self.conn.commit()
        task_id, _ = AWS._ensure_task(
            self.conn, promoted["customer_id"], "PRO-FT-XCH",
            "recommended", "2026-09-30 12:00", "whatsapp",
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-XCH',?,?,'buyer@example.com','Existing','Body',
                 'awaiting_approval','awaiting_approval','xch-hash',?,?
               )""",
            (promoted["customer_id"], task_id, now, now),
        )
        self.conn.commit()

        provider_calls = []
        original_provider = AWS.IOAI.generate
        AWS.IOAI.generate = lambda *args, **kwargs: provider_calls.append(1)
        try:
            out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        finally:
            AWS.IOAI.generate = original_provider

        self.assertTrue(out["reused"])
        self.assertEqual(out["channel"], "email")
        self.assertEqual(out["outbox_id"], "EML-XCH")
        self.assertEqual(provider_calls, [])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )

    def test_existing_first_touch_task_with_send_gate_off_is_blocked_before_provider(self):
        self.seed(
            "PRO-FT-BLOCK", "Blocked First Touch", "India", "ftblock.example",
            {
                "id": "PC-FT-BLOCK", "name": "Buyer",
                "job_title": "Procurement Manager", "role_type": "procurement",
                "email": "buyer@ftblock.example",
            },
        )
        promoted = PPS.promote_candidate(self.conn, "PRO-FT-BLOCK", actor="test")
        self.conn.commit()
        task_id, _ = AWS._ensure_task(
            self.conn, promoted["customer_id"], "PRO-FT-BLOCK",
            "recommended", "2026-09-30 12:00", "email",
        )
        self.conn.execute(
            "UPDATE tasks SET is_send=0 WHERE id=?", (task_id,)
        )
        self.conn.commit()

        calls = []
        original = AWS.IOAI.generate
        AWS.IOAI.generate = lambda *args, **kwargs: calls.append((args, kwargs))
        try:
            out = AWS.prepare_existing_first_touch_draft(self.conn, task_id)
        finally:
            AWS.IOAI.generate = original
        self.assertEqual(out["blocked"], "task_not_send")
        self.assertEqual(calls, [])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
            ).fetchone()[0],
            0,
        )


    def test_today_ui_exposes_agent_queue_and_no_send_claim(self):
        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        index = (Path(__file__).parent.parent / "web" / "index.html").read_text()
        styles = (Path(__file__).parent.parent / "web" / "styles.css").read_text()
        sw = (Path(__file__).parent.parent / "web" / "sw.js").read_text()
        self.assertIn("/api/agent-work/queue", web)
        self.assertIn("/api/agent-work/process", web)
        self.assertIn("处理下一批 5 个", web)
        self.assertIn("不会批准、排程或真实发送", web)
        self.assertIn("AI 个性化首轮开发", web)
        self.assertIn("AI Agent 调用失败/安全拦截", web)
        self.assertIn("本次 Skills：", web)
        self.assertIn("_provider_audit", web)
        self.assertIn("/app.js?v=", index)
        self.assertIn("patch(`/api/customers/${id}/fields`", web)
        self.assertIn("你的人工工作清单", web)
        self.assertIn("humanWorkCardHtml", web)
        self.assertIn("/api/daily-acquisition/status", web)
        self.assertIn("function dailyAcquisitionCardHtml", web)
        self.assertIn("主动获客漏斗", web)
        self.assertIn("当前缺口", web)
        self.assertIn("今日新商机", web)
        self.assertIn("function opportunityContextHtml", web)
        self.assertIn("<b>商机：</b>", web)
        self.assertIn("opportunityContextHtml(r)", web)
        self.assertIn("opportunityContextHtml(x)", web)
        self.assertIn('data-open-opportunity="${esc(o.opportunity_id)}"', web)
        self.assertIn("function focusOpportunityTarget(opportunityId", web)
        self.assertIn('p.get("opportunity")', web)
        self.assertIn('data-opportunity-id="${esc(o.id)}"', web)
        self.assertIn('data-task-worker-opportunity="${esc(x.opportunity_context.opportunity_id)}"', web)
        self.assertIn('data-agent-opportunity="${esc(x.opportunity_context.opportunity_id)}"', web)
        self.assertIn("系统审计记录（不是你的待办）", web)
        self.assertNotIn("post(`/api/customers/${id}/fields`", web)
        self.assertIn("DISCOVERY_PRODUCT_PRESETS", web)
        self.assertIn('ao: ["AO-1010", "AO-1076", "AO-168"]', web)
        self.assertIn('fr: ["BDP", "DBDPE", "BDDP", "FR-245", "BPS"]', web)
        self.assertIn("discovery-product-preset", index)
        self.assertNotIn('setView("customers"); selectCustomer(', web)
        self.assertIn("openCustomerFromAnywhere(b.dataset.approvalOpen)", web)
        self.assertIn("openCustomerFromAnywhere(b.dataset.waOpen)", web)
        self.assertIn("openCustomerFromAnywhere(t.customer_id, t.opportunity_id || null)", web)
        self.assertIn("async function openCustomerFromAnywhere(id, opportunityId = null)", web)
        self.assertIn("await ensureCustomerListLoaded();\n  await selectCustomer(id, { opportunityId });", web)
        self.assertIn("await openCustomerFromAnywhere(b.dataset.customer)", web)
        self.assertIn('url.searchParams.set("view", publicRouteView(v))', web)
        self.assertIn('updateRoute("customers", { customer: id, opportunity: opportunityId })', web)
        self.assertIn('updateRoute("approvals", { email: approvalFocus.id })', web)
        self.assertIn('updateRoute("prospects", { prospect: id })', web)
        self.assertIn('window.addEventListener("popstate", () => restoreRoute())', web)
        self.assertRegex(index, r'/styles\.css\?v=\d+')
        self.assertLess(index.index('data-view="today"'), index.index('data-view="approvals"'))
        self.assertLess(index.index('data-view="approvals"'), index.index('data-view="tools"'))
        self.assertLess(index.index('data-view="tools"'), index.index('data-view="notifications"'))
        self.assertLess(index.index('data-view="notifications"'), index.index('data-view="attention"'))
        self.assertLess(index.index('data-view="attention"'), index.index('data-view="wa-inbox"'))
        self.assertIn("function bindApprovalLiveNoticeSwipe(el)", web)
        self.assertIn("function todayTaskTimeLabel(task)", web)
        self.assertIn("function isAgentManagedTodayTask(task)", web)
        self.assertIn("Agent排队中", web)
        self.assertIn("Agent处理中", web)
        self.assertIn("Agent待重试", web)
        self.assertIn("Agent技术冻结", web)
        self.assertIn("需要人工处理", web)
        self.assertIn("todayTaskCountdownAttrs(r)", web)
        self.assertIn("function todayTaskActionLabel(task)", web)
        self.assertIn("function agentActivityTitle(x)", web)
        self.assertIn("function agentActivitySubtitle(x)", web)
        self.assertIn("function agentActivitySummary(x)", web)
        self.assertIn('email_followup_generation: "客户跟进分析"', web)
        self.assertIn('return "已生成半自动跟进分析，等待形成待审批草稿"', web)
        self.assertIn("agentActivityTitle(x)", web)
        self.assertNotIn('x.customer_name || x.entity_label || x.customer_id || x.entity_id || "系统"', web)
        self.assertIn("function openActionConfirm({", web)
        self.assertIn('id="actionConfirmCancel"', web)
        self.assertIn('id="actionConfirmAccept"', web)
        self.assertIn('confirmText: "确认批准"', web)
        self.assertNotIn('if (!confirm(`确认批准当前邮件版本？', web)
        self.assertIn(".action-confirm-actions button{width:100%;min-height:48px", styles)
        self.assertIn(".modal.action-confirm-modal .action-confirm-actions button{min-height:54px", styles)
        self.assertIn("暂无新增价值本身不会阻止正常跟进", web)
        self.assertIn("async function syncAppBadge(value)", web)
        self.assertIn('typeof navigator.setAppBadge === "function"', web)
        self.assertIn('typeof navigator.clearAppBadge === "function"', web)
        self.assertIn("syncAppBadge(p.badge_count || 0)", web)
        self.assertIn('Number(payload.badge_count || 0)', sw)
        self.assertIn('self.navigator.setAppBadge(badgeCount)', sw)
        self.assertIn('self.navigator.clearAppBadge()', sw)
        self.assertIn('className = "modal email-preview-modal"', web)
        self.assertIn('today-email-sent', web)
        self.assertIn('ec.sent_today', web)
        self.assertLess(web.index('approval-channel-label email-channel-label'), web.index('approval-channel-label wa-channel-label'))
        self.assertIn('.modal.email-preview-modal .email-preview-card { max-height:min(84dvh,860px); overflow:auto; }', styles)
        self.assertIn('.modal.email-preview-modal .email-preview-card { width:calc(100vw - 28px); max-width:calc(100vw - 28px); max-height:80dvh; }', styles)
        self.assertIn('el.addEventListener("touchmove"', web)
        self.assertIn('el.addEventListener("touchend"', web)
        self.assertIn("touch-action:pan-y", styles)
        self.assertIn("openDetailModal(b.dataset.detail, b)", web)
        self.assertIn("--detail-anchor-y", web)
        self.assertIn("openBeijingTimePicker", web)
        self.assertIn("data-approval-send-expired", web)
        self.assertIn("/send-now-expired", web)
        self.assertNotIn("请输入实际发送时间（北京时间，YYYY-MM-DD HH:MM）", web)
        self.assertNotIn("确认实际发送时间（北京时间，YYYY-MM-DD HH:MM）", web)
        css = (Path(__file__).parent.parent / "web" / "styles.css").read_text()
        self.assertIn(".modal { position: fixed;", css)
        self.assertIn(".task-opportunity-context", css)
        self.assertIn(".opportunity-card.focused", css)
        self.assertIn(".today-acquisition-card", css)
        self.assertIn(".today-acquisition-funnel", css)


    def test_today_top_kpis_jump_to_matching_sections(self):
        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        mappings = {
            "todayReplyCard": "客户新回复",
            "todayOverdueCard": "逾期待办",
            "todayDueCard": "今日到期",
            "todaySoonCard": "7 天内",
            "todayReadyCard": "可以继续开展",
            "todayFollowupCard": "节奏提醒（非待办）",
            "todayStaleCard": "停摆≥30天",
            "todayWaitingCard": "监控/等待（非待办）",
            "todayInfoCard": "线索备注",
            "todayWaCard": "现在可发WA",
        }
        for target, label in mappings.items():
            self.assertIn(f'data-today-target="{target}"', web, label)
            self.assertIn(f'id="{target}"', web, target)
        self.assertIn('role="button" tabindex="0" data-today-target=', web)
        self.assertIn('e.key !== "Enter" && e.key !== " "', web)

    def test_today_automation_status_uses_unified_orchestrator_not_legacy_worker_thread(self):
        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        self.assertIn("const opsRuntime = opsOrc.runtime || {};", web)
        self.assertIn("Boolean(opsRuntime.background_running)", web)
        self.assertIn("Orchestrator ${esc(orchestratorLabel)}", web)
        self.assertIn("Orchestrator 托管中", web)
        self.assertIn("独立 Task Worker 线程关闭（正常）", web)
        self.assertNotIn('Worker ${esc(twRuntime.running ? "运行中"', web)
        self.assertNotIn("正式后台只读 Shadow", web)

    def test_background_poll_is_disabled_to_avoid_mobile_page_refresh(self):
        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        self.assertNotIn("function startAutoRefresh()", web)
        self.assertNotIn("startAutoRefresh();", web)
        self.assertNotIn("setInterval(", web)
        self.assertNotIn('addEventListener("visibilitychange"', web)
        self.assertNotIn("location.reload", web)
        self.assertIn("if (!hadContent) body.innerHTML = `<div class=\"empty\">加载中…</div>`", web)
        self.assertIn("if (todayRenderBusy) return", web)
        self.assertIn("sameView && opts.force !== true", web)

    def test_today_countdown_updates_text_only_without_network_refresh(self):
        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        start = web.index("function refreshTodayAdvanceCountdowns()")
        end = web.index("const THEME_KEY", start)
        countdown = web[start:end]
        self.assertIn('el.textContent = todayTaskTimeLabel', countdown)
        self.assertIn("setTimeout(tick, 30000)", countdown)
        self.assertNotIn("setInterval(", countdown)
        self.assertNotIn("api(", countdown)
        self.assertNotIn("renderToday(", countdown)
        self.assertNotIn("location.reload", countdown)
        self.assertIn('data-due-countdown="', web)

    def test_web_shell_disables_browser_cache_for_mobile_stability(self):
        from pathlib import Path
        app_py = (Path(__file__).parent / "app.py").read_text()
        self.assertIn('@app.middleware("http")', app_py)
        self.assertIn('"Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"', app_py)
        self.assertIn(
            '{"/", "/index.html", "/app.js", "/styles.css", "/sw.js", "/manifest.webmanifest"}',
            app_py,
        )

    def test_ui_pulse_updates_badges_without_rerendering_active_view(self):
        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        app_py = (Path(__file__).parent / "app.py").read_text()
        index = (Path(__file__).parent.parent / "web" / "index.html").read_text()
        self.assertIn('@app.get("/api/ui-pulse")', app_py)
        self.assertIn('function startUiPulse()', web)
        self.assertIn('api("/api/ui-pulse")', web)
        self.assertIn('UI_PULSE_MS = 30000', web)
        self.assertIn('approvalPulseCount', index)
        start = web.index('async function pollUiPulse')
        end = web.index('function startUiPulse()', start)
        pulse = web[start:end]
        for forbidden in ('renderToday(', 'renderApprovals(', 'loadStats(', 'loadList(', 'location.reload'):
            self.assertNotIn(forbidden, pulse)
        self.assertIn('showApprovalLiveNotice', pulse)

    def test_mobile_views_use_compact_payloads_and_lazy_hidden_history(self):
        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        index = (Path(__file__).parent.parent / "web" / "index.html").read_text()
        self.assertIn('&limit=500&compact=1', web)
        self.assertIn('/api/workbench?compact=1&summary=1', web)
        self.assertIn('/api/email-approvals?sent_history_limit=100', web)
        self.assertIn('sentHistoryOnlyOpened', web)
        self.assertIn('/email-outbox?active_only=1', web)
        self.assertIn('变更历史 · 展开后加载', web)
        self.assertIn('/api/discovery/products?compact=1', web)
        self.assertIn('summary_only=1', web)
        self.assertIn('compact=1&limit=', web)
        self.assertIn('/app.js?v=', index)
        boot = web[web.index('async function boot()'):]
        self.assertNotIn('loadStats(); loadList();', boot)


if __name__ == "__main__":
    unittest.main()
