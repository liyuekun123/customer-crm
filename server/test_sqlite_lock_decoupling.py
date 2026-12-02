"""Isolated two-connection SQLite concurrency tests for P0-2 & P1-3 release drain.

Every test uses an isolated temporary SQLite database (never touching production
databases) and probes write-lock availability via an independent second SQLite
connection with timeout=0 + BEGIN IMMEDIATE.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

os.environ["CRM_TEST_MODE"] = "1"

import db
import crm_contact_research_service as CRS
import email_bounce_contact_recovery as EBCR
import email_followup_service as EFS
import email_followup_sync as EFSYNC
import ai_writing_correspondence_adapter as CORR_ADAPTER
import quickemailverification_service as QEV
import sqlite_performance_monitor as MONITOR
import web_push_service as WPS


def assert_other_writer_can_lock(db_path: str) -> None:
    """Prove no SQLite RESERVED/EXCLUSIVE writer lock is held by any connection."""
    probe = sqlite3.connect(db_path, timeout=0)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.rollback()
    finally:
        probe.close()


class SqliteLockDecouplingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="crm-lock-test-")
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test_crm.db")
        self._old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.addCleanup(setattr, db, "DB_PATH", self._old_db_path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.conn.commit()
        self.addCleanup(self.conn.close)

    def test_qev_gate_historical_reachability_released_before_ai_in_correspondence_adapter(self):
        """QEV.gate -> _mark_historical opens a write tx; correspondence adapter must commit it before calling AI."""
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,norm_name,domain,country,status,created_at,updated_at) "
            "VALUES('CUS-Q1','Alpha Polymer','alpha polymer','alpha.example','Germany','已联系',?,?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,role_class,verify_result,email_mx,is_do_not_send) "
            "VALUES('CON-Q1','CUS-Q1','Buyer','buyer@alpha.example','采购','通过',1,0)"
        )
        self.conn.commit()

        proof = {
            "allowed": True,
            "reason": None,
            "evidence": "actual_sent_email",
            "evidence_id": "EML-HIST-1",
            "checked_at": now,
        }
        observed = {"called": False}

        def fake_provider(ctx):
            observed["called"] = True
            self.assertFalse(self.conn.in_transaction)
            assert_other_writer_can_lock(self.path)
            return {"suggested_subject": "Re: Follow-up", "suggested_body": "Checking in."}

        with patch.object(QEV, "required", return_value=True), \
             patch.object(QEV, "historical_reachability", return_value=proof), \
             patch.object(QEV, "contrary_delivery_evidence", return_value=None), \
             patch.object(CORR_ADAPTER.FLAGS, "mode", return_value="legacy"):
            out = CORR_ADAPTER.generate(
                self.conn, "CUS-Q1", "CON-Q1", {"customer": {"id": "CUS-Q1"}},
                lane="followup", legacy_provider=fake_provider,
            )
        self.assertTrue(observed["called"])
        self.assertEqual(out["suggested_subject"], "Re: Follow-up")
        row = self.conn.execute(
            "SELECT status FROM crm_qev_verifications WHERE email='buyer@alpha.example'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "historical_reachable")

    def test_correspondence_adapter_releases_writer_before_provider_call(self):
        """Even if a pre-provider step dirtied conn, legacy_provider runs unlocked."""
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,norm_name,domain,country,status,created_at,updated_at) "
            "VALUES('CUS-A1','Beta Plastics','beta plastics','beta.example','Italy','已联系',?,?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,role_class,verify_result,email_mx,is_do_not_send) "
            "VALUES('CON-A1','CUS-A1','Buyer','buyer@beta.example','采购','通过',1,0)"
        )
        self.conn.commit()
        # Simulate an open implicit write transaction prior to adapter entry.
        self.conn.execute("UPDATE customers SET updated_at=? WHERE id='CUS-A1'", (now,))
        self.assertTrue(self.conn.in_transaction)

        observed = {"called": False}
        def fake_provider(ctx):
            observed["called"] = True
            self.assertFalse(self.conn.in_transaction)
            assert_other_writer_can_lock(self.path)
            return {"suggested_subject": "Follow-up", "suggested_body": "Hello"}

        with patch.object(QEV, "required", return_value=False), \
             patch.object(CORR_ADAPTER.FLAGS, "mode", return_value="legacy"):
            out = CORR_ADAPTER.generate(
                self.conn, "CUS-A1", "CON-A1", {"customer": {"id": "CUS-A1"}},
                lane="followup", legacy_provider=fake_provider,
            )
        self.assertTrue(observed["called"])
        self.assertEqual(out["suggested_subject"], "Follow-up")

    def test_multi_site_contact_research_releases_writer_between_sites(self):
        """Persisting site #1 contacts must not hold SQLite write lock while crawling site #2."""
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,norm_name,domain,country,status,source_primary,created_at,updated_at) "
            "VALUES('CUS-M1','Gamma Resin','gamma resin','gamma.example','Spain','待开发','Prospect Discovery',?,?)",
            (now, now),
        )
        self.conn.commit()

        calls = []
        def fake_research(site, products):
            calls.append(site)
            # Before every site crawl (especially site #2 after site #1 persisted a contact!),
            # another connection must be able to acquire the SQLite write lock immediately.
            assert_other_writer_can_lock(self.path)
            if len(calls) == 1:
                return {
                    "website": site,
                    "contact_research_status": "general_contact_only",
                    "pages": [{"url": site, "text": "Gamma Resin official contact page"}],
                    "contacts": [{
                        "name": "",
                        "email": "info@gamma.example",
                        "role": "general",
                        "role_class": "通用",
                        "source_url": site,
                    }],
                    "matches": [],
                    "errors": [],
                }
            return {
                "website": site,
                "contact_research_status": "no_contact",
                "pages": [{"url": site, "text": "Gamma Resin about page"}],
                "contacts": [],
                "matches": [],
                "errors": [],
            }

        res = CRS.research_customer_contacts(
            self.conn,
            "CUS-M1",
            research_fn=fake_research,
            allow_official_referral=True,
            official_page_hints=["https://gamma.example/contact", "https://gamma.example/about"],
        )
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(calls), 2)

    def test_web_push_send_pending_releases_writer_between_deliveries(self):
        """Updating delivery #1 must commit before delivery #2 performs external HTTP push."""
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO web_push_subscriptions(id,endpoint,p256dh,auth,enabled,created_at,updated_at) "
            "VALUES('SUB-1','https://push.example/1','k1','a1',1,?,?)",
            (now, now),
        )
        for idx in (1, 2):
            key = f"approval:EML-T{idx}"
            self.conn.execute(
                "INSERT INTO web_push_alert_state(source_key,category,source_ref,title,body,target_url,priority,"
                "active,activation_no,activated_at,first_seen_at,last_seen_at) "
                "VALUES(?,'approval',?,'Title','Body','/',1,1,1,?,?,?)",
                (key, f"EML-T{idx}", now, now, now),
            )
            self.conn.execute(
                "INSERT INTO web_push_deliveries(id,source_key,activation_no,subscription_id,status,attempts,created_at,updated_at) "
                "VALUES(?,?,1,'SUB-1','pending',0,?,?)",
                (f"WPD-{idx}", key, now, now),
            )
        self.conn.commit()

        sent_ids = []
        def fake_send(row, private_key):
            sent_ids.append(row["id"])
            self.assertFalse(self.conn.in_transaction)
            assert_other_writer_can_lock(self.path)
            return True, 201, None

        with patch.object(WPS, "ENABLED", True), \
             patch.object(WPS, "_keychain_private_key", return_value="fake-key"), \
             patch.object(WPS, "_send_one", side_effect=fake_send), \
             patch.object(WPS.PUSH_SCOPE, "push_scoped_mode", return_value=False):
            out = WPS.send_pending(self.conn, limit=10)
        self.assertEqual(out["sent"], 2)
        self.assertEqual(len(sent_ids), 2)

    def test_bounce_recovery_releases_writer_before_mx_and_ai_draft(self):
        """Persisting candidates & contact MX verification must release write lock before AI."""
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,norm_name,domain,country,status,created_at,updated_at) "
            "VALUES('CUS-B1','Delta Compound','delta compound','delta.example','France','已联系',?,?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,status,sent_at,created_at,updated_at) "
            "VALUES('EML-OLD-1','CUS-B1','old@delta.example','Intro','Hi','sent',?,?,?)",
            (now, now, now),
        )
        self.conn.execute(
            "INSERT INTO email_bounces(id,imap_folder,imap_uid,recipient,status_code,diagnostic,bounced_at,outbox_id,customer_id,match_status,created_at,updated_at) "
            "VALUES('BNC-1','INBOX','1','old@delta.example','5.1.1','550 5.1.1 User unknown',?,'EML-OLD-1','CUS-B1','applied',?,?)",
            (now, now, now),
        )
        self.conn.execute(
            "INSERT INTO email_bounce_contact_recovery(id,bounce_id,customer_id,old_outbox_id,old_email,state,attempts,next_attempt_at,created_at,updated_at) "
            "VALUES('BCR-1','BNC-1','CUS-B1','EML-OLD-1','old@delta.example','queued',0,?,?,?)",
            (now, now, now),
        )
        self.conn.commit()
        rec = dict(self.conn.execute("SELECT * FROM email_bounce_contact_recovery WHERE id='BCR-1'").fetchone())

        def fake_research(site, products):
            assert_other_writer_can_lock(self.path)
            return {
                "website": "https://delta.example/contact",
                "contact_research_status": "general_contact_only",
                "pages": [{
                    "url": "https://delta.example/contact",
                    "text": "Contact purchasing at sourcing@delta.example for polymer additives.",
                }],
                "contacts": [],
                "matches": [],
                "errors": [],
            }

        def fake_provider(payload):
            assert_other_writer_can_lock(self.path)
            return {
                "candidates": [{
                    "name": "Purchasing Team",
                    "email": "sourcing@delta.example",
                    "role": "Purchasing",
                    "role_class": "采购",
                    "source_url": "https://delta.example/contact",
                    "evidence_quote": "sourcing@delta.example",
                }]
            }

        def fake_mx(addr, check_mx=True):
            self.assertFalse(self.conn.in_transaction)
            assert_other_writer_can_lock(self.path)
            return {"syntax_ok": True, "result": "通过", "mx_status": "ok"}

        def fake_draft(conn, r, contact, kind):
            self.assertFalse(conn.in_transaction)
            assert_other_writer_can_lock(self.path)
            conn.execute(
                "INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,created_at,updated_at) "
                "VALUES('EML-REPL-1','CUS-B1',?,'sourcing@delta.example','Replacement','Hi','awaiting_approval','awaiting_approval',?,?)",
                (contact["id"], now, now),
            )
            return "EML-REPL-1"

        with patch.object(EBCR.CHECK, "check", side_effect=fake_mx), \
             patch.object(EBCR, "_create_replacement_draft", side_effect=fake_draft):
            out = EBCR.work_once(
                self.conn, rec, research_fn=fake_research, provider_fn=fake_provider,
            )
            self.conn.commit()
        self.assertEqual(out["state"], "awaiting_approval")
        self.assertEqual(out["draft_id"], "EML-REPL-1")

    def test_monitor_records_slow_transaction_opener_source(self):
        """Performance monitor must report static file:line opener for long transactions."""
        mon = MONITOR.Monitor()
        token = object()
        mon.opened(token, "crm", Path(self.path))
        t0 = time.monotonic()
        mon.record(token, "crm", "execute", 1.0, None, True, t0, None, tx_source="quickemailverification_service.py:366")
        mon.record(token, "crm", "commit", 1.0, None, False, t0 + 3.5, None)
        report = mon.collect()
        tx_sources = [s for s in report["slow_sources"] if s["operation"] == "transaction"]
        self.assertEqual(len(tx_sources), 1)
        self.assertEqual(tx_sources[0]["source"], "quickemailverification_service.py:366")
        self.assertGreaterEqual(tx_sources[0]["max_ms"], 3400)

    def test_email_followup_sync_stops_between_items_on_release_drain(self):
        """Follow-up batch loop must yield cleanly when release_drain is holding."""
        candidates = [
            {"task_id": "TSK-1", "customer_id": "CUS-1"},
            {"task_id": "TSK-2", "customer_id": "CUS-2"},
            {"task_id": "TSK-3", "customer_id": "CUS-3"},
        ]
        processed = []
        holding_state = {"active": False}

        def fake_generate(conn, task_id, **kwargs):
            processed.append(task_id)
            holding_state["active"] = True
            return {"status": "generated", "created_draft": True}

        import release_drain as DRAIN
        import dispatch_dependency_state as DEP
        with patch.object(EFSYNC, "due_candidates", return_value=candidates), \
             patch.object(EFSYNC.AIP, "provider_status", return_value={"enabled": True, "configured": True}), \
             patch.object(EFSYNC.AIP, "quota_wait_state", return_value=None), \
             patch.object(DEP, "reconcile_tasks", return_value={}), \
             patch.object(DEP, "active_task_email", return_value=False), \
             patch.object(DEP, "followup_wait", return_value=False), \
             patch.object(EFSYNC.EFS, "generate_for_task", side_effect=fake_generate), \
             patch.object(DRAIN, "holding", side_effect=lambda svc, root=None: holding_state["active"]):
            summary = EFSYNC.generate_due(limit=10, conn_factory=lambda: db.get_conn(self.path))
        self.assertEqual(processed, ["TSK-1"])
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary.get("skipped"), "release_drain")


if __name__ == "__main__":
    unittest.main()
