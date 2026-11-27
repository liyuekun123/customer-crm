"""Synthetic M708/M709 verification; no IMAP, SMTP or real AI call."""
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import email_ai_provider as PROVIDER
import multi_sales_imap_integrity_m708 as IMAP
import multi_sales_provider_attribution_m709 as EXEC
import multi_sales_legacy_ai_guard_m706 as OLD
from fastapi import HTTPException


class ImmutableReceiptTests(unittest.TestCase):
    def setUp(self):
        self.inbound={
            "imap_folder":"INBOX","imap_uidvalidity":"567","imap_uid":"82",
            "message_id":"<syn-82@example.test>","subject":"Re: test",
            "body_text":"Synthetic inquiry only"}
        self.event={
            "source_hash":IMAP.source_hash("INBOX","567","82",
                                           "<syn-82@example.test>"),
            "message_id":"<syn-82@example.test>",
            "subject":"Re: test","body":"Synthetic inquiry only"}

    def test_legacy_cross_record_matches_and_detects_changes(self):
        self.assertTrue(IMAP.check_linked_event(
            self.inbound,self.event,require_legacy_hash=True))
        for field,forged in (
            ("imap_uid","83"),("imap_uidvalidity","568"),
            ("imap_folder","JUNK"),("message_id","<other@example.test>"),
            ("subject","Re: forged"),("body_text","altered")):
            with self.subTest(field=field):
                bad={**self.inbound,field:forged}
                with self.assertRaises(IMAP.ReceiptIntegrityError):
                    IMAP.check_linked_event(
                        bad,self.event,require_legacy_hash=True)
        with self.assertRaises(IMAP.ReceiptIntegrityError):
            IMAP.check_linked_event(
                self.inbound,{**self.event,"source_hash":None},
                require_legacy_hash=True)

    def test_private_event_uses_separate_provenance_protocol(self):
        nonlegacy={"source_hash":"EV-IN","message_id":None,
                   "subject":"RE: test","body":"Timeline text"}
        self.assertTrue(IMAP.check_linked_event(
            self.inbound,nonlegacy,require_legacy_hash=False))
        with self.assertRaises(IMAP.ReceiptIntegrityError):
            IMAP.check_linked_event(
                self.inbound,nonlegacy,require_legacy_hash=True)


class ProviderExecutionAttributionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m709_fake_attribution_")
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"synthetic.sqlite"
        self.old_db=db.DB_PATH
        db.DB_PATH=self.path
        self.addCleanup(setattr,db,"DB_PATH",self.old_db)
        conn=db.get_conn()
        db.init_db(conn)
        conn.close()

    @staticmethod
    def meta(context,task="classify_inbound_inquiry_v1"):
        return PROVIDER._provider_audit_meta(
            task,"m709-fake",context,
            {"version":"test","jev_routing":{
                "scope":"narrow semantic judgment only"}},
            [],"2026-11-04 11:00:00")

    def test_scope_is_not_taken_from_untrusted_customer_prompt(self):
        ctx={"inbound_id":"INB-SYN","actor_user_id":"usr_foreign",
             "user":{"id":"usr_wrong"}}
        with EXEC.source(actor_user_id="usr_alex",
            trigger="inquiry_intake_workflow",inbound_id="INB-SYN"):
            meta=self.meta(ctx)
            self.assertEqual(
                meta["execution_attribution"]["actor_user_id"],"usr_alex")
            self.assertEqual(
                meta["execution_attribution"]["trigger"],
                "inquiry_intake_workflow")
            self.assertTrue(PROVIDER._persist_provider_call_audit(
                meta,status="completed"))
            other=self.meta({"inbound_id":"INB-OTHER"})
            self.assertEqual(other["execution_attribution"]["status"],
                             "unattributed")
        self.assertEqual(self.meta(ctx)["execution_attribution"]["status"],
                         "unattributed")
        with db.get_conn() as conn:
            stored=json.loads(conn.execute(
                "SELECT jev_policy_json FROM provider_call_audit WHERE id=?",
                (meta["audit_id"],)).fetchone()[0])
        audit=stored["_execution_attribution"]
        self.assertEqual(audit["actor_user_id"],"usr_alex")
        self.assertNotIn("usr_foreign",str(stored))
        self.assertEqual(stored["scope"],"narrow semantic judgment only")

    def test_scope_nested_and_concurrent_requests_are_isolated(self):
        with EXEC.source(actor_user_id="usr_alex",
            trigger="authenticated_manual_reply",inbound_id="INB-ONE"):
            one=self.meta({"inbound_id":"INB-ONE"},
                          task="analyze_customer_reply_v1")
            with EXEC.source(actor_user_id="usr_iris",
                trigger="authenticated_employee_reply",
                inbound_id="INB-TWO",mailbox_account_id="mail_iris"):
                two=self.meta({"inbound_id":"INB-TWO"},
                              task="analyze_customer_reply_v1")
            restored=self.meta({"inbound_id":"INB-ONE"},
                               task="analyze_customer_reply_v1")
            self.assertEqual(one["execution_attribution"]["actor_user_id"],
                             "usr_alex")
            self.assertEqual(two["execution_attribution"]["actor_user_id"],
                             "usr_iris")
            self.assertEqual(restored["execution_attribution"]["actor_user_id"],
                             "usr_alex")
            values=[]
            def worker():
                values.append(self.meta({"inbound_id":"INB-ONE"},
                                   task="analyze_customer_reply_v1")
                              ["execution_attribution"]["status"])
            thread=threading.Thread(target=worker)
            thread.start();thread.join(timeout=5)
            self.assertEqual(values,["unattributed"])

    def test_invalid_claim_and_context_mismatch_fail_closed(self):
        with self.assertRaises(ValueError):
            with EXEC.source(actor_user_id="usr_alex",
                trigger="engineering_manual_but_claim_background",
                inbound_id="INB-SYN"):
                pass
        with EXEC.source(actor_user_id="usr_alex",
            trigger="background_reply_worker",inbound_id="INB-ONE"):
            self.assertEqual(self.meta({"inbound_id":"INB-OTHER"})
                ["execution_attribution"]["reason"],
                "input_inbound_not_matching_scope")
            self.assertEqual(self.meta({"inbound_id":"INB-ONE"})
                ["execution_attribution"]["reason"],
                "provider_task_not_matching_execution_scope")


if __name__=="__main__":unittest.main()
