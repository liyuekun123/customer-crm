"""M711: real worker/pipeline code with synthetic signed 4193 scans only.

No production IMAP, SMTP, customer or provider calls. Each test uses a
temporary SQLite copy of a fictitious two-account fixture and a fake
Ed25519 mailbox signer.
"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import multi_sales_imap_attestation_m710 as ATTEST
import multi_sales_inbound_worker as WORKER
import multi_sales_inbound_pipeline as PIPE
import multi_sales_inbound_review as REVIEW
import multi_sales_mailbox as MAIL
from test_lanjing_native_employee_inbox import NativeAccountIngestTests


class SignedAccountWorkerTests(unittest.TestCase):
    def setUp(self):
        fixture=NativeAccountIngestTests(
            methodName="test_native_only_commissioned_account_is_polled")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        private=Ed25519PrivateKey.generate()
        self.seed=private.private_bytes(
            serialization.Encoding.Raw,serialization.PrivateFormat.Raw,
            serialization.NoEncryption())
        self.public=ATTEST.public_key_b64(self.seed)
        self.pin=Path(fixture.tmp.name)/"synthetic_public_pins.json"
        self.pin.write_text(json.dumps({
            "version":ATTEST.VERSION,
            "accounts":{"mail_b":self.public},
            "required_accounts":["mail_b"]}))
        env=patch.dict(os.environ,{
            "LANJING_IMAP_TRUSTED_KEYS_FILE":str(self.pin),
            "LANJING_IMAP_ATTESTATION_REQUIRE_SIGNED":"0"})
        env.start()
        self.addCleanup(env.stop)

    def bridge(self,records,*,unsigned=False,mutate=False):
        def endpoint(req):
            if req.url.path=="/health":
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING",
                    "mailbox_id":"b@lanjingchemical.com"})
            if req.url.path=="/imap/bootstrap":
                return httpx.Response(200,json={
                    "ok":True,"uidvalidity":"gen-b","after_uid":10})
            if req.url.path not in ("/imap/replies","/imap/bounces"):
                raise AssertionError("Not a synthetic email endpoint")
            payload=json.loads(req.content)
            selected=[dict(x) for x in records
                      if int(x["uid"])>int(payload["after_uid"])]
            response={"ok":True,"status":"scanned","folder":"INBOX",
                      "uidvalidity":"gen-b",
                      "after_uid":int(payload["after_uid"]),
                      "records":selected}
            if not unsigned:
                response=ATTEST.sign_scan(
                    response,private_seed=self.seed,
                    account_id="mail_b",
                    mailbox_id="b@lanjingchemical.com",
                    endpoint=req.url.path,
                    request_nonce=payload["receipt_nonce"],
                    folder=payload["folder"],
                    after_uid=payload["after_uid"])
            if mutate and selected:
                response["records"][0]["subject"]="Altered after signing"
            return httpx.Response(200,json=response)
        return MAIL.EmailAccountTransport(
            transport=httpx.MockTransport(endpoint),allowed_ports={4193})

    def run_one(self,records,*,stream="replies",**options):
        return WORKER.run_one(
            owner_user_id="usr_b",account_id="mail_b",stream=stream,
            transport=self.bridge(records,**options),
            conn_factory=self.fixture.conn,worker_id="synthetic-signed-worker")

    def test_real_worker_signed_reply_is_applied_once_with_audit_provenance(self):
        item=self.fixture.source.reply("b",message="signed-iris")
        first=self.run_one([item])
        self.assertTrue(first["ok"],first)
        self.assertEqual(first["status"],"complete")
        self.assertEqual(first["applied"],1)
        self.assertTrue(first["attestation_verified"])
        self.assertEqual(first["attestation_key_id"],
                         ATTEST.key_id(self.public))
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT status FROM customers WHERE id='C-b'"
            ).fetchone()[0],"已回复")
            self.assertEqual(conn.execute(
                "SELECT status FROM customers WHERE id='C-c'"
            ).fetchone()[0],"待跟进")
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_account_message_receipts"
            ).fetchone()[0],1)
            self.assertEqual(conn.execute(
                "SELECT attribution_method FROM activity_attribution "
                "WHERE channel_account_id='mail_b' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0],"signed_imap_account_inbound")
            last=conn.execute(
                "SELECT last_result_json FROM email_account_sync_leases "
                "WHERE account_id='mail_b' AND stream='replies'").fetchone()[0]
            recent=json.loads(last)
            self.assertTrue(recent["attestation_verified"])
            self.assertEqual(recent["attestation_key_id"],
                             ATTEST.key_id(self.public))
            self.assertEqual(len(recent["attestation_scan_sha256"]),64)
        second=self.run_one([item])
        self.assertTrue(second["ok"],second)
        self.assertEqual(second["applied"],0)
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_inbound").fetchone()[0],1)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],2)

    def test_signed_unknown_inquiry_retained_for_owner_review_with_proof(self):
        inquiry=self.fixture.source.reply("b",message="signed-unknown")
        inquiry.pop("in_reply_to")
        result=self.run_one([inquiry])
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["quarantined"],1)
        with self.fixture.conn() as conn:
            row=conn.execute(
                "SELECT account_id,assigned_user_id,evidence_json "
                "FROM email_account_inbound_review").fetchone()
            self.assertEqual((row["account_id"],row["assigned_user_id"]),
                             ("mail_b","usr_b"))
            proof=json.loads(row["evidence_json"])["_imap_receipt_proof"]
            self.assertTrue(proof["verified"])
            self.assertEqual(proof["key_id"],ATTEST.key_id(self.public))
            self.assertNotIn("signature",proof)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_inbound").fetchone()[0],0)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM customers").fetchone()[0],2)
            pending=REVIEW.list_assigned(conn,"usr_b",limit=20)
            self.assertEqual(len(pending),1)
            self.assertTrue(pending[0]["imap_receipt_signed"])
            self.assertNotIn("_imap_receipt_proof",pending[0])

    @staticmethod
    def external_client_reply():
        return {"uid":"12","kind":"reply","from_addr":"bbuyer@example.test",
                "to":["b@lanjingchemical.com"],"cc":[],
                "in_reply_to":"<external-mailbird@lanjingchemical.com>",
                "references":["<signed-prior@example.test>",
                              "<external-mailbird@lanjingchemical.com>"],
                "message_id":"<external-continuation@example.test>",
                "subject":"Re: Fake inquiry","body_text":"New buyer request",
                "received_at_bj":"2026-11-17 21:53:43"}

    def test_external_mail_client_continuation_is_accepted_from_signed_prior_reply(self):
        prior=self.fixture.source.reply("b",uid="11",message="signed-prior")
        self.assertEqual(self.run_one([prior])["applied"],1)
        follow=self.external_client_reply()
        second=self.run_one([prior,follow])
        self.assertTrue(second["ok"],second)
        self.assertEqual(second["applied"],1)
        self.assertEqual(second["quarantined"],0)
        with self.fixture.conn() as conn:
            row=conn.execute("SELECT customer_id,mailbox_account_id,match_status,"
                             "event_id FROM email_inbound WHERE imap_uid='12'").fetchone()
            self.assertEqual(tuple(row[:3]),("C-b","mail_b","applied"))
            self.assertTrue(row[3])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)
        self.assertEqual(self.run_one([prior,follow])["applied"],0)

    def test_quarantined_signed_external_client_reply_recovers_on_next_empty_scan(self):
        prior=self.fixture.source.reply("b",uid="11",message="signed-prior")
        self.assertEqual(self.run_one([prior])["applied"],1)
        follow=self.external_client_reply()
        previous_match=PIPE._reply_match
        def old_rule(conn,account,owner,mailbox,item):
            if str(item.get("uid"))=="12":
                return None,"original_message_not_unique_or_missing"
            return previous_match(conn,account,owner,mailbox,item)
        with patch.object(PIPE,"_reply_match",side_effect=old_rule):
            quarantined=self.run_one([prior,follow])
        self.assertEqual(quarantined["quarantined"],1,quarantined)
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT status FROM email_account_inbound_review").fetchone()[0],"needs_review")
        recovery=self.run_one([prior,follow])
        self.assertTrue(recovery["ok"],recovery)
        self.assertEqual(recovery["checked"],0)
        self.assertEqual(recovery["recovered"],1)
        self.assertEqual(recovery["applied"],1)
        with self.fixture.conn() as conn:
            review=conn.execute("SELECT status,linked_customer_id FROM email_account_inbound_review").fetchone()
            self.assertEqual(tuple(review),("recovered","C-b"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],2)
            receipt=conn.execute("SELECT event_id FROM email_account_message_receipts WHERE uid=12").fetchone()
            self.assertTrue(receipt[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)
        self.assertEqual(self.run_one([prior,follow])["recovered"],0)

    def test_external_continuation_requires_prior_receipt_and_valid_event_integrity(self):
        prior=self.fixture.source.reply("b",uid="11",message="signed-prior")
        self.assertEqual(self.run_one([prior])["applied"],1)
        follow=self.external_client_reply()
        with self.fixture.conn() as conn:
            conn.execute("UPDATE events SET source_hash='bad' WHERE direction='in'")
            conn.commit()
        rejected=self.run_one([prior,follow])
        self.assertEqual(rejected["quarantined"],1,rejected)
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)

    def test_unsigned_or_tampered_iris_batch_cannot_modify_or_advance(self):
        item=self.fixture.source.reply("b",message="reject-downgrade")
        for options in ({"unsigned":True},{"mutate":True}):
            with self.subTest(options=options):
                run=self.run_one([item],**options)
                self.assertEqual(run["status"],"error",run)
                with self.fixture.conn() as conn:
                    self.assertEqual(conn.execute(
                        "SELECT count(*) FROM email_account_sync_cursors"
                    ).fetchone()[0],0)
                    self.assertEqual(conn.execute(
                        "SELECT count(*) FROM email_inbound"
                    ).fetchone()[0],0)
                    self.assertEqual(conn.execute(
                        "SELECT status FROM customers WHERE id='C-b'"
                    ).fetchone()[0],"待跟进")

    def test_owner_becomes_ambiguous_before_commit_rolls_back_signed_mail(self):
        original=PIPE.process_batch
        def add_owner(conn,**kwargs):
            result=original(conn,**kwargs)
            conn.execute("""INSERT INTO user_channel_bindings(
                user_id,account_id,permission,active,is_default)
                VALUES('usr_c','mail_b','owner',1,0)""")
            return result
        item=self.fixture.source.reply("b",message="owner-fenced")
        with patch.object(WORKER.PIPE,"process_batch",side_effect=add_owner):
            result=self.run_one([item])
        self.assertEqual(result["status"],"error",result)
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_account_sync_cursors"
            ).fetchone()[0],0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_inbound"
            ).fetchone()[0],0)
            self.assertEqual(conn.execute(
                "SELECT status FROM customers WHERE id='C-b'"
            ).fetchone()[0],"待跟进")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM user_channel_bindings "
                "WHERE account_id='mail_b'"
            ).fetchone()[0],1)

    def test_signed_read_error_preserves_last_successful_uid_for_retry(self):
        valid=self.fixture.source.reply("b",uid="11",message="signed-first")
        unreadable={"uid":"12","kind":"error","error":"Synthetic transient parser failure"}
        first=self.run_one([valid,unreadable])
        self.assertEqual(first["status"],"partial_error",first)
        self.assertTrue(first["attestation_verified"])
        self.assertEqual(first["last_uid"],11)
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT last_uid FROM email_account_sync_cursors "
                "WHERE account_id='mail_b' AND stream='replies'"
            ).fetchone()[0],11)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_account_message_receipts"
            ).fetchone()[0],1)
        retry=self.fixture.source.reply("b",uid="12",message="signed-second")
        second=self.run_one([valid,retry])
        self.assertTrue(second["ok"],second)
        self.assertEqual(second["last_uid"],12)
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_account_message_receipts"
            ).fetchone()[0],2)

    def test_signed_bounce_is_owner_scoped_no_automatic_send(self):
        item={"uid":"11","kind":"bounce","bounces":[{
            "original_message_id":"<out-b@lanjing.test>",
            "recipient":"bbuyer@example.test",
            "original_recipient_confirmed":True,
            "action":"failed","status_code":"5.1.1",
            "diagnostic":"Synthetic mailbox unavailable",
            "bounced_at":"2026-10-29 11:00:00"}]}
        with patch.dict(os.environ,{
            "CRM_MULTI_INBOUND_STREAMS":"replies,bounces"}):
            result=self.run_one([item],stream="bounces")
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["applied"],1)
        self.assertTrue(result["attestation_verified"])
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_bounces WHERE mailbox_account_id='mail_b'"
            ).fetchone()[0],1)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_bounces WHERE mailbox_account_id='mail_c'"
            ).fetchone()[0],0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],2)


if __name__=="__main__":
    unittest.main()
