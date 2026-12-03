"""Isolated tests for synchronous approval-time QEV verification and catch-all policy."""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import db
import multi_sales_iris_dispatch_proof as PHYSICAL
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_personal_writer_m651 as WRITER
import qev_delivery_policy as P
import quickemailverification_service as Q


def _qev_body(email: str, *, result: str = "valid", reason: str = "accepted_email",
              safe_to_send: str = "true", accept_all: str = "false",
              role: str = "false", disposable: str = "false") -> dict:
    return {
        "result": result,
        "reason": reason,
        "disposable": disposable,
        "accept_all": accept_all,
        "role": role,
        "free": "false",
        "email": email,
        "user": email.split("@")[0],
        "domain": email.split("@")[1],
        "safe_to_send": safe_to_send,
        "did_you_mean": "",
        "success": "true",
    }


def _real_qev_review(conn, uid, email_id, expected_content_hash=""):
    row, _ = DRAFT._mine(conn, uid, email_id)
    reasons = P.errors(conn, row)
    return {
        "business_checks_passed": not reasons,
        "blocking_reasons": reasons,
    }


class QEVApprovalPolicyTests(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.addCleanup(self.c.close)
        db.init_db(self.c)
        Q.ensure_schema(self.c)
        self.c.execute(
            "INSERT INTO customers(id,name,domain,status) VALUES('CUS-1','Synthetic Co','example.test','待开发')"
        )
        self.c.execute(
            """INSERT INTO contacts(id,customer_id,name,email,source,verify_result,email_mx,verified_at,is_do_not_send)
               VALUES('CON-1','CUS-1','Chris','chris@example.test','External Agent API:https://example.test/contact','通过',1,'2026-12-03 10:00:00',0)"""
        )
        self.c.execute(
            """INSERT INTO crm_qev_api_audit(email,requested_at,result)
               VALUES('seed@example.test','2026-12-03 09:00:00','passed')"""
        )

    def _insert_qev(self, email: str, *, status="uncertain", verdict="valid",
                    safe_to_send=0, accept_all=1, role_email=0, disposable=0):
        self.c.execute(
            """INSERT OR REPLACE INTO crm_qev_verifications
               (email,status,verdict,reason,safe_to_send,accept_all,role_email,disposable,checked_at,valid_until,updated_at)
               VALUES(?,?,?,'accepted_email',?,?,?,?,'2026-12-03 10:00:00','2026-12-04 10:00:00','2026-12-03 10:00:00')""",
            (email, status, verdict, safe_to_send, accept_all, role_email, disposable),
        )

    def _manual_meta(self, addresses: list[str]) -> str:
        return json.dumps({
            "manual_recipient_authorization": {
                "source": "crm_user_editor",
                "addresses": addresses,
                "at": "2026-12-03 10:00:00",
            }
        })

    def test_accept_all_valid_manual_authorized_passes_4180_and_4193(self):
        self._insert_qev("chris@example.test", status="uncertain", verdict="valid",
                         safe_to_send=0, accept_all=1, disposable=0)
        meta = self._manual_meta(["chris@example.test"])
        row = {
            "id": "EML-CA1",
            "customer_id": "CUS-1",
            "contact_id": "CON-1",
            "to_addr": "Chris@example.test",
            "cc": None,
            "ai_metadata_json": meta,
        }
        self.assertEqual(P.errors(self.c, row), [])
        self.assertTrue(P.errors(self.c, {**row, "ai_metadata_json": "{}"}))
        self.assertTrue(P.errors(self.c, {
            **row,
            "ai_metadata_json": self._manual_meta(["other@example.test"]),
        }))
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,status,approval_status,body_text,content_hash,ai_metadata_json)
               VALUES('EML-CA1','CUS-1','CON-1','Chris@example.test','approved','approved','hello','h',?)""",
            (meta,),
        )
        with self.assertRaises(PHYSICAL.ApprovalProofError) as ctx:
            PHYSICAL.verify(self.c, {"external_id": "EML-CA1", "approved": True}, mode="schedule")
        self.assertNotIn("QEV", str(ctx.exception))

    def test_hard_blocks_never_bypassed_by_manual_authorization(self):
        meta = self._manual_meta(["chris@example.test"])
        row = {
            "customer_id": "CUS-1",
            "contact_id": "CON-1",
            "to_addr": "chris@example.test",
            "ai_metadata_json": meta,
        }
        self._insert_qev("chris@example.test", status="blocked", verdict="invalid",
                         safe_to_send=0, accept_all=0, disposable=0)
        errs = P.errors(self.c, row)
        self.assertTrue(any("无效" in e for e in errs), errs)

        self._insert_qev("chris@example.test", status="uncertain", verdict="valid",
                         safe_to_send=0, accept_all=1, disposable=1)
        self.assertTrue(P.errors(self.c, row))

        self._insert_qev("chris@example.test", status="uncertain", verdict="valid",
                         safe_to_send=0, accept_all=1, disposable=0)
        self.c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-1'")
        self.assertTrue(P.errors(self.c, row))


class QEVApprovalSyncTests(unittest.TestCase):
    def setUp(self):
        from test_multi_sales_m652_signed_enqueue import RealRouteSeparateFictionalLedgers
        self.fixture = RealRouteSeparateFictionalLedgers(
            "test_success_one_remote_job_and_repeat_never_posts_again"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fx = self.fixture
        self.db = self.fx.db
        self.uid = self.fx.uid
        self.eid = self.fx.id
        self.hash = self.fx.hash
        conn = self.fx.base.conn
        Q.ensure_schema(conn)
        conn.execute(
            "INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES('prior@example.test','2026-12-01 09:00:00','passed')"
        )
        conn.execute(
            "DELETE FROM crm_qev_verifications WHERE email=lower(?)",
            (self.fx.base.row()["to_addr"],),
        )
        conn.commit()
        # Sanity check: before approval, the unverified To address is blocked by QEV.
        self.assertTrue(any("qev_verification_pending" in e for e in P.errors(conn, self.fx.base.row())))

    def test_approve_synchronously_verifies_unverified_to_and_succeeds_when_valid(self):
        to_addr = Q.normalize(self.fx.base.row()["to_addr"])
        calls = []

        def fake_transport(addr, key):
            calls.append(addr)
            return _qev_body(addr, result="valid", safe_to_send="true", accept_all="false")

        with patch.dict(os.environ, {"CRM_QEV_API_KEY": "test-key", "CRM_QEV_REQUIRE_BEFORE_AI": "1"}), \
             patch.object(WRITER.REVIEW, "inspect", side_effect=_real_qev_review), \
             patch.object(Q, "_default_transport", side_effect=fake_transport), \
             patch.object(Q, "_mx_lookup", return_value=("ok", 2)):
            res = WRITER.approve(
                self.db,
                self.uid,
                self.eid,
                DRAFT.ApprovalIn(expected_content_hash=self.hash, approved_by=self.uid),
            )
        self.assertTrue(res["ok"])
        self.assertEqual(calls, [to_addr])
        self.assertEqual(self.fx.base.row()["status"], "approved")
        # Completed verdict must never trigger a second paid QEV call
        with patch.dict(os.environ, {"CRM_QEV_API_KEY": "test-key", "CRM_QEV_REQUIRE_BEFORE_AI": "1"}):
            again = Q.verify_outbox_recipients_for_approval(
                self.db,
                self.fx.base.row(),
                transport=fake_transport,
                mx_resolver=lambda _a: ("ok", 2),
            )
        self.assertEqual(again["attempted"], [])
        self.assertEqual(calls, [to_addr])

    def test_approve_synchronously_verifies_and_blocks_when_invalid(self):
        to_addr = Q.normalize(self.fx.base.row()["to_addr"])
        calls = []

        def fake_transport(addr, key):
            calls.append(addr)
            return _qev_body(addr, result="invalid", reason="rejected_email",
                             safe_to_send="false", accept_all="false")

        with patch.dict(os.environ, {"CRM_QEV_API_KEY": "test-key", "CRM_QEV_REQUIRE_BEFORE_AI": "1"}), \
             patch.object(WRITER.REVIEW, "inspect", side_effect=_real_qev_review), \
             patch.object(Q, "_default_transport", side_effect=fake_transport), \
             patch.object(Q, "_mx_lookup", return_value=("ok", 2)):
            with self.assertRaises(HTTPException) as ctx:
                WRITER.approve(
                    self.db,
                    self.uid,
                    self.eid,
                    DRAFT.ApprovalIn(expected_content_hash=self.hash, approved_by=self.uid),
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("无效", str(ctx.exception.detail))
        self.assertEqual(calls, [to_addr])
        self.assertEqual(self.fx.base.row()["status"], "awaiting_approval")

    def test_cc_only_unverified_never_triggers_qev_api_call(self):
        to_addr = Q.normalize(self.fx.base.row()["to_addr"])
        conn = self.fx.base.conn
        conn.execute(
            """INSERT INTO crm_qev_verifications
               (email,status,verdict,reason,safe_to_send,accept_all,role_email,disposable,checked_at,valid_until,updated_at)
               VALUES(?,'passed','valid','accepted_email',1,0,0,0,'2026-12-03 10:00:00','2026-12-17 10:00:00','2026-12-03 10:00:00')""",
            (to_addr,),
        )
        conn.commit()
        row = {**self.fx.base.row(), "cc": "unverified-cc@example.test"}
        calls = []
        with patch.dict(os.environ, {"CRM_QEV_API_KEY": "test-key", "CRM_QEV_REQUIRE_BEFORE_AI": "1"}):
            res = Q.verify_outbox_recipients_for_approval(
                self.db,
                row,
                transport=lambda a, k: calls.append(a) or _qev_body(a),
                mx_resolver=lambda _a: ("ok", 2),
            )
        self.assertEqual(res["attempted"], [])
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
