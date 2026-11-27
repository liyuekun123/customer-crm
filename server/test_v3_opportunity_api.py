import os
import shutil
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix="crm-v3-api-")
DB = os.path.join(TMP, "test.db")
os.environ["CRM_DB"] = DB
os.environ["EMAIL_RESULT_SYNC_ENABLED"] = "0"
os.environ["EMAIL_BOUNCE_SYNC_ENABLED"] = "0"
os.environ["EMAIL_REPLY_SYNC_ENABLED"] = "0"
os.environ["EMAIL_AI_SYNC_ENABLED"] = "0"
os.environ["EMAIL_FOLLOWUP_SYNC_ENABLED"] = "0"
os.environ["WHATSAPP_RESULT_SYNC_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402
import app as APP  # noqa: E402
import db as DBMOD  # noqa: E402
from db import get_conn, now_str  # noqa: E402
import inbound_reply_task_service as IRT  # noqa: E402


class V3OpportunityApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_db_path = DBMOD.DB_PATH
        DBMOD.DB_PATH = DB
        cls.client_ctx = TestClient(APP.app)
        cls.client = cls.client_ctx.__enter__()
        conn = get_conn()
        now = now_str()
        conn.execute(
            "INSERT OR REPLACE INTO products(code,name,category,source) VALUES('AO-1010','Antioxidant 1010','ANTIOXIDANTS','test catalog')"
        )
        conn.execute(
            "INSERT INTO customers(id,name,status,excluded,profile_md,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("CUS-V3API", "V3 API Customer", "待背调", 0, "polymer converter", now, now),
        )
        conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,is_do_not_send) VALUES('CON-V3API','CUS-V3API','Buyer','buyer@example.com',0)"
        )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        cls.client_ctx.__exit__(None, None, None)
        DBMOD.DB_PATH = cls.old_db_path
        shutil.rmtree(TMP, ignore_errors=True)

    def test_v3_routes_create_read_patch_and_next_action(self):
        r = self.client.get("/api/v3/opportunity-stages")
        self.assertEqual(r.status_code, 200)
        self.assertIn("qualified", [x["value"] for x in r.json()["stages"]])

        r = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={
                "product_codes": ["AO-1010"],
                "application": "PP masterbatch",
                "demand_summary": "Customer has a specific antioxidant project",
                "priority": "high",
                "next_action": "Confirm annual volume",
                "next_action_at": "2026-10-05 10:00",
                "stage": "ready_to_contact",
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        opp = r.json()
        oid = opp["id"]
        self.assertEqual(opp["product_codes"], ["AO-1010"])
        self.assertEqual(opp["priority"], "high")
        self.assertEqual(opp["demand_summary"], "Customer has a specific antioxidant project")
        self.assertEqual(opp["next_action"], "Confirm annual volume")
        conn = get_conn()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM tasks WHERE opportunity_id=?", (oid,)).fetchone()[0],
            0,
        )
        conn.close()

        task_resp = self.client.post(
            "/api/customers/CUS-V3API/tasks",
            json={
                "action": "确认 AO-1010 商机需求",
                "due_date": "2026-10-03 10:00:00",
                "opportunity_id": oid,
            },
        )
        self.assertEqual(task_resp.status_code, 200, task_resp.text)
        self.assertEqual(task_resp.json()["opportunity_id"], oid)
        conn = get_conn()
        task_row = conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=?", (task_resp.json()["task_id"],)
        ).fetchone()
        conn.close()
        self.assertEqual(task_row["opportunity_id"], oid)

        r = self.client.get("/api/workbench", params={"date": "2026-10-02", "compact": 1})
        self.assertEqual(r.status_code, 200, r.text)
        workbench = r.json()
        workbench_rows = []
        for bucket in ("reply_pending", "overdue", "due_today", "soon", "ready", "waiting", "info", "linkedin"):
            workbench_rows.extend(workbench.get(bucket) or [])
        linked_row = next(x for x in workbench_rows if x.get("id") == task_resp.json()["task_id"])
        self.assertEqual(linked_row["opportunity_id"], oid)
        self.assertEqual(linked_row["opportunity_context"]["opportunity_id"], oid)
        self.assertEqual(linked_row["opportunity_context"]["product_codes"], ["AO-1010"])

        r = self.client.get(f"/api/v3/customers/CUS-V3API/opportunity-cards")
        self.assertEqual(r.status_code, 200, r.text)
        cards = r.json()
        self.assertEqual(cards["customer_id"], "CUS-V3API")
        self.assertGreaterEqual(cards["total"], 1)
        current_card = next(x for x in cards["items"] if x["id"] == oid)
        self.assertEqual(current_card["open_task_count"], 1)
        self.assertEqual(current_card["open_tasks"][0]["id"], task_resp.json()["task_id"])
        self.assertEqual(current_card["next_best_action"]["action"], "explicit_next_action")
        self.assertEqual(current_card["next_best_action"]["label"], "Confirm annual volume")

        r = self.client.get(f"/api/v3/opportunities/{oid}", params={"card": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["open_task_count"], 1)
        self.assertIn("next_best_action", r.json())

        r = self.client.get(f"/api/v3/opportunities/{oid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["customer_id"], "CUS-V3API")

        r = self.client.get(f"/api/v3/opportunities/{oid}/next-action")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["action"], "explicit_next_action")
        self.assertEqual(r.json()["label"], "Confirm annual volume")
        self.assertIn("已明确记录的下一动作", r.json()["reason"])
        self.assertFalse(r.json()["auto_execute"])

        r = self.client.patch(
            f"/api/v3/opportunities/{oid}",
            json={
                "title": "Edited AO project",
                "product_codes": ["AO-1010"],
                "application": "Cable compound",
                "demand_summary": "Customer confirmed AO-1010 requirement",
                "commercial_context": "Sample discussion pending",
                "priority": "normal",
                "next_action": "Confirm sample quantity",
                "next_action_at": "2026-10-06 11:00",
                "reason": "api edit test",
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        edited = r.json()
        self.assertEqual(edited["title"], "Edited AO project")
        self.assertEqual(edited["stage"], "ready_to_contact")
        self.assertEqual(edited["commercial_context"], "Sample discussion pending")
        self.assertEqual(edited["next_action"], "Confirm sample quantity")
        conn = get_conn()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM tasks WHERE opportunity_id=?", (oid,)).fetchone()[0],
            1,
        )
        conn.close()

        r = self.client.get("/api/v3/opportunities", params={"customer_id": "CUS-V3API"})
        self.assertEqual(r.status_code, 200)
        self.assertIn(oid, [x["id"] for x in r.json()["items"]])

    def test_stage_api_requires_lost_reason_and_reopen_clears_close_fields(self):
        r = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={"title": "Stage API project", "application": "Cable", "stage": "qualified"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        oid = r.json()["id"]
        task = self.client.post(
            "/api/customers/CUS-V3API/tasks",
            json={"action": "Keep this task open", "due_date": "2026-10-08 10:00:00", "opportunity_id": oid},
        )
        self.assertEqual(task.status_code, 200, task.text)
        before_tasks = get_conn()
        before_count = before_tasks.execute("SELECT COUNT(*) FROM tasks WHERE opportunity_id=?", (oid,)).fetchone()[0]
        before_tasks.close()

        r = self.client.patch(f"/api/v3/opportunities/{oid}", json={"stage": "lost", "reason": "ui stage test"})
        self.assertEqual(r.status_code, 400, r.text)
        r = self.client.patch(
            f"/api/v3/opportunities/{oid}",
            json={"stage": "lost", "closed_reason": "project cancelled", "reason": "ui stage test"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["closed_at"])
        self.assertEqual(r.json()["closed_reason"], "project cancelled")
        r = self.client.patch(
            f"/api/v3/opportunities/{oid}", json={"stage": "engaged", "reason": "reopen test"}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["closed_at"])
        self.assertIsNone(r.json()["closed_reason"])
        r = self.client.patch(f"/api/v3/opportunities/{oid}", json={"stage": "lost", "reason": "second loss"})
        self.assertEqual(r.status_code, 400, r.text)
        r = self.client.patch(f"/api/v3/opportunities/{oid}", json={"stage": "won", "reason": "won test"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["closed_at"])
        conn = get_conn()
        after_count = conn.execute("SELECT COUNT(*) FROM tasks WHERE opportunity_id=?", (oid,)).fetchone()[0]
        conn.close()
        self.assertEqual(after_count, before_count)

    def test_reply_review_next_task_inherits_opportunity_and_does_not_dedupe_other_opportunity(self):
        first = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={"title": "Reply AO project", "product_codes": ["AO-1010"], "application": "Cable"},
        )
        self.assertEqual(first.status_code, 200, first.text)
        oid = first.json()["id"]
        second = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={"title": "Reply other project", "application": "Coating"},
        )
        self.assertEqual(second.status_code, 200, second.text)
        other_oid = second.json()["id"]

        conn = get_conn()
        now = now_str()
        event_id = "EVT-V3-REPLY-NEXT"
        conn.execute(
            """INSERT OR REPLACE INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (event_id, "CUS-V3API", "email", "in", "客户回复", "2099-01-01 09:00:00",
             "Please prepare COA", "test", "v3-reply-next", now),
        )
        review = IRT.ensure_reply_review_task(
            conn, "CUS-V3API", reply_event_id=event_id, channel="email",
            body="Please prepare COA", reply_at_bj="2099-01-01 09:00:00", opportunity_id=oid,
        )
        conn.commit()
        conn.close()
        self.assertTrue(review["created"])

        other_task = self.client.post(
            "/api/customers/CUS-V3API/tasks",
            json={
                "action": "Prepare requested COA",
                "due_date": "2099-01-02 10:00:00",
                "kind": "action",
                "opportunity_id": other_oid,
            },
        )
        self.assertEqual(other_task.status_code, 200, other_task.text)

        result = self.client.post(
            f"/api/reply-review/tasks/{review['id']}/next-task",
            json={"action": "Prepare requested COA", "due_date": "2099-01-02 10:00:00", "kind": "action"},
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["created"])
        self.assertEqual(result.json()["opportunity_id"], oid)
        self.assertNotEqual(result.json()["next_task_id"], other_task.json()["task_id"])
        conn = get_conn()
        next_row = conn.execute("SELECT opportunity_id,status FROM tasks WHERE id=?", (result.json()["next_task_id"],)).fetchone()
        other_row = conn.execute("SELECT opportunity_id,status FROM tasks WHERE id=?", (other_task.json()["task_id"],)).fetchone()
        conn.close()
        self.assertEqual(next_row["opportunity_id"], oid)
        self.assertEqual(next_row["status"], "open")
        self.assertEqual(other_row["opportunity_id"], other_oid)
        self.assertEqual(other_row["status"], "open")

    def test_quotes_use_explicit_opportunity_and_reject_cross_customer_assignment(self):
        a = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={"title": "Quote AO project", "product_codes": ["AO-1010"], "application": "Cable"},
        )
        b = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={"title": "Quote UV project", "application": "Coating"},
        )
        self.assertEqual(a.status_code, 200, a.text)
        self.assertEqual(b.status_code, 200, b.text)
        ao_oid, uv_oid = a.json()["id"], b.json()["id"]

        conn = get_conn()
        now = now_str()
        conn.execute(
            "INSERT OR IGNORE INTO customers(id,name,status,excluded,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("CUS-V3API-OTHER", "Other Customer", "待背调", 0, now, now),
        )
        conn.commit()
        conn.close()
        other = self.client.post(
            "/api/v3/customers/CUS-V3API-OTHER/opportunities",
            json={"title": "Other customer project", "application": "Cable"},
        )
        self.assertEqual(other.status_code, 200, other.text)
        other_oid = other.json()["id"]

        created = self.client.post(
            "/api/customers/CUS-V3API/quotes",
            json={"opportunity_id": ao_oid, "product_code": "AO-1010", "price": 2.8, "currency": "USD", "unit": "kg"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        qid = created.json()["id"]
        listed = self.client.get("/api/quotes", params={"customer": "CUS-V3API"})
        self.assertEqual(listed.status_code, 200, listed.text)
        row = next(x for x in listed.json()["items"] if x["id"] == qid)
        self.assertEqual(row["opportunity_id"], ao_oid)
        self.assertEqual(row["opportunity_title"], "Quote AO project")

        moved = self.client.patch(f"/api/quotes/{qid}", json={"opportunity_id": uv_oid})
        self.assertEqual(moved.status_code, 200, moved.text)
        conn = get_conn()
        self.assertEqual(conn.execute("SELECT opportunity_id FROM quotes WHERE id=?", (qid,)).fetchone()["opportunity_id"], uv_oid)
        conn.close()

        wrong = self.client.patch(f"/api/quotes/{qid}", json={"opportunity_id": other_oid})
        self.assertEqual(wrong.status_code, 409, wrong.text)
        cleared = self.client.patch(f"/api/quotes/{qid}", json={"opportunity_id": None})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        conn = get_conn()
        self.assertIsNone(conn.execute("SELECT opportunity_id FROM quotes WHERE id=?", (qid,)).fetchone()["opportunity_id"])
        conn.close()

    def test_whatsapp_reply_review_requires_explicit_opportunity_then_next_task_inherits(self):
        ao = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={"title": "WA AO project", "product_codes": ["AO-1010"], "application": "Cable"},
        )
        uv = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={"title": "WA UV project", "application": "Coating"},
        )
        self.assertEqual(ao.status_code, 200, ao.text)
        self.assertEqual(uv.status_code, 200, uv.text)
        ao_oid, uv_oid = ao.json()["id"], uv.json()["id"]
        conn = get_conn()
        now = now_str()
        event_id = "EVT-V3-WA-UNSCOPED"
        conn.execute(
            """INSERT OR REPLACE INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (event_id, "CUS-V3API", "whatsapp", "in", "客户回复", "2099-02-01 09:00:00",
             "Please prepare the requested documents", "test", "v3-wa-unscoped", now),
        )
        review = IRT.ensure_reply_review_task(
            conn, "CUS-V3API", reply_event_id=event_id, channel="whatsapp",
            body="Please prepare the requested documents", reply_at_bj="2099-02-01 09:00:00",
        )
        conn.commit()
        conn.close()
        self.assertTrue(review["created"])

        context = self.client.get(f"/api/reply-review/tasks/{review['id']}")
        self.assertEqual(context.status_code, 200, context.text)
        self.assertIsNone(context.json()["task"]["opportunity_id"])
        self.assertIn(ao_oid, [x["id"] for x in context.json()["opportunities"]])
        self.assertIn(uv_oid, [x["id"] for x in context.json()["opportunities"]])

        assigned = self.client.patch(
            f"/api/reply-review/tasks/{review['id']}/opportunity", json={"opportunity_id": ao_oid},
        )
        self.assertEqual(assigned.status_code, 200, assigned.text)
        self.assertEqual(assigned.json()["opportunity_id"], ao_oid)

        conn = get_conn()
        now = now_str()
        conn.execute(
            "INSERT OR IGNORE INTO customers(id,name,status,excluded,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("CUS-V3API-WA-OTHER", "WA Other Customer", "待背调", 0, now, now),
        )
        conn.commit()
        conn.close()
        other = self.client.post(
            "/api/v3/customers/CUS-V3API-WA-OTHER/opportunities",
            json={"title": "WA other customer project", "application": "Cable"},
        )
        self.assertEqual(other.status_code, 200, other.text)
        wrong = self.client.patch(
            f"/api/reply-review/tasks/{review['id']}/opportunity", json={"opportunity_id": other.json()["id"]},
        )
        self.assertEqual(wrong.status_code, 409, wrong.text)

        next_task = self.client.post(
            f"/api/reply-review/tasks/{review['id']}/next-task",
            json={"action": "Prepare WA requested documents", "due_date": "2099-02-02 10:00:00", "kind": "action"},
        )
        self.assertEqual(next_task.status_code, 200, next_task.text)
        self.assertEqual(next_task.json()["opportunity_id"], ao_oid)
        conn = get_conn()
        next_row = conn.execute("SELECT opportunity_id FROM tasks WHERE id=?", (next_task.json()["next_task_id"],)).fetchone()
        uv_rows = conn.execute("SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND source_event_id=?", (uv_oid, event_id)).fetchone()[0]
        conn.close()
        self.assertEqual(next_row["opportunity_id"], ao_oid)
        self.assertEqual(uv_rows, 0)

    def test_sample_tracking_api_requires_real_logistics_evidence_and_advances_trial_on_delivery(self):
        created = self.client.post(
            "/api/v3/customers/CUS-V3API/opportunities",
            json={
                "title": "API sample tracking project",
                "product_codes": ["AO-1010"],
                "application": "PP trial",
                "stage": "quote_sample",
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        oid = created.json()["id"]
        conn = get_conn()
        now = now_str()
        sample_id = "SMP-V3API-TRACK"
        conn.execute(
            """INSERT INTO opportunity_samples(
                 id,opportunity_id,customer_id,product_code,status,note,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (
                sample_id, oid, "CUS-V3API", "AO-1010",
                "awaiting_shipment_confirmation",
                "customer sample request confirmed; shipment not yet confirmed",
                now, now,
            ),
        )
        conn.commit()
        conn.close()

        listed = self.client.get(f"/api/v3/opportunities/{oid}/samples")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["total"], 1)
        self.assertEqual(listed.json()["items"][0]["status"], "awaiting_shipment_confirmation")

        card = self.client.get(f"/api/v3/opportunities/{oid}", params={"card": True})
        self.assertEqual(card.status_code, 200, card.text)
        self.assertEqual(card.json()["sample_count"], 1)
        self.assertEqual(card.json()["samples"][0]["id"], sample_id)

        premature_delivery = self.client.post(
            f"/api/v3/samples/{sample_id}/delivery",
            json={"delivered_at": "2026-10-06 09:30:00"},
        )
        self.assertEqual(premature_delivery.status_code, 400, premature_delivery.text)

        weak_shipment = self.client.post(
            f"/api/v3/samples/{sample_id}/shipment",
            json={"shipped_at": "2026-10-05 09:00:00"},
        )
        self.assertEqual(weak_shipment.status_code, 400, weak_shipment.text)

        shipped = self.client.post(
            f"/api/v3/samples/{sample_id}/shipment",
            json={
                "courier": "DHL",
                "tracking_no": "DHL-V3API-001",
                "shipped_at": "2026-10-05 09:00:00",
                "shipping_details": "Customer-confirmed delivery address",
                "requested_qty": "500 g",
            },
        )
        self.assertEqual(shipped.status_code, 200, shipped.text)
        self.assertEqual(shipped.json()["sample"]["status"], "shipped")
        self.assertEqual(shipped.json()["sample"]["tracking_no"], "DHL-V3API-001")
        stage_before_delivery = self.client.get(f"/api/v3/opportunities/{oid}")
        self.assertEqual(stage_before_delivery.json()["stage"], "quote_sample")

        delivered = self.client.post(
            f"/api/v3/samples/{sample_id}/delivery",
            json={"delivered_at": "2026-10-06 09:30:00", "feedback_after_days": 7},
        )
        self.assertEqual(delivered.status_code, 200, delivered.text)
        self.assertTrue(delivered.json()["opportunity_advanced"])
        self.assertEqual(delivered.json()["opportunity_stage"], "trial")
        self.assertEqual(delivered.json()["feedback_due_at"], "2026-10-13 10:00:00")
        conn = get_conn()
        feedback = conn.execute(
            """SELECT task_type,due_date,is_send,requires_approval FROM tasks
               WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_trial_feedback'""",
            (oid,),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(feedback)
        self.assertEqual(feedback["due_date"], "2026-10-13 10:00:00")
        self.assertEqual(feedback["is_send"], 1)
        self.assertEqual(feedback["requires_approval"], 1)

        completed = self.client.post(
            f"/api/v3/samples/{sample_id}/feedback-complete",
            json={"note": "Feedback was reviewed; no automatic success/failure inference."},
        )
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["sample"]["status"], "completed")

    def test_customer_opportunity_cards_unknown_customer_is_404(self):
        r = self.client.get("/api/v3/customers/CUS-NOT-FOUND/opportunity-cards")
        self.assertEqual(r.status_code, 404)


    def test_customer_detail_ui_reads_opportunity_cards_and_create_edit_forms(self):
        from pathlib import Path
        web_dir = Path(__file__).parent.parent / "web"
        web = (web_dir / "app.js").read_text()
        css = (web_dir / "styles.css").read_text()
        self.assertIn("/api/v3/customers/${id}/opportunity-cards", web)
        self.assertIn("function opportunityCardsHtml", web)
        self.assertIn("商机 · ${oppCards.total || 0} 个", web)
        self.assertIn("关联开放待办", web)
        self.assertIn("普通首轮开发仍由现有客户待办 / Auto Worker 推进", web)
        self.assertIn("btnAddOpportunity", web)
        self.assertIn("function openOpportunityCreateForm", web)
        self.assertIn("/api/v3/customers/${encodeURIComponent(customerId)}/opportunities", web)
        self.assertIn("商机只用于明确的产品、应用或客户项目", web)
        self.assertIn("至少填写产品牌号、应用项目或需求摘要中的一项", web)
        self.assertIn('bindProductCheck("#opp_products", "#opp_product_check")', web)
        self.assertIn("data-edit-opportunity", web)
        self.assertIn("function openOpportunityEditForm", web)
        self.assertIn("?card=true", web)
        self.assertIn("这里只修改商机资料，不修改业务阶段", web)
        self.assertIn('bindProductCheck("#oppe_products", "#oppe_product_check")', web)
        self.assertIn("客户详情编辑商机资料", web)
        self.assertIn("data-stage-opportunity", web)
        self.assertIn("function openOpportunityStageForm", web)
        self.assertIn("/api/v3/opportunity-stages", web)
        self.assertIn("标记失单必须填写关闭原因", web)
        self.assertIn("确认将该商机标记为已成交", web)
        self.assertIn("确认重新打开这个已关闭商机", web)
        self.assertIn("客户详情人工更新商机阶段", web)
        self.assertIn("function opportunitySamplesHtml", web)
        self.assertIn("data-sample-shipment", web)
        self.assertIn("data-sample-delivery", web)
        self.assertIn("data-sample-feedback", web)
        self.assertIn("function openSampleShipmentForm", web)
        self.assertIn("function openSampleDeliveryForm", web)
        self.assertIn("function openSampleFeedbackForm", web)
        self.assertIn("发送过样品邮件不等于已寄出", web)
        self.assertIn("快递公司或运单号至少填写一项", web)
        self.assertIn("不会自动判断客户测试结果", web)
        self.assertIn("/api/v3/samples/${encodeURIComponent(sampleId)}/shipment", web)
        self.assertIn("/api/v3/samples/${encodeURIComponent(sampleId)}/delivery", web)
        self.assertIn("/api/v3/samples/${encodeURIComponent(sampleId)}/feedback-complete", web)
        self.assertIn(".opportunity-sample", css)
        self.assertIn('id="q_opp"', web)
        self.assertIn("系统不会按牌号自动猜商机", web)
        self.assertIn("data-editquote", web)
        self.assertIn('/api/reply-review/tasks/${encodeURIComponent(taskId)}/opportunity', web)
        self.assertIn('id="rrOpportunity"', web)
        self.assertIn("这里只接受人工明确选择，不按产品关键词自动猜商机", web)
        self.assertIn(".opportunity-card", css)



if __name__ == "__main__":
    unittest.main()
