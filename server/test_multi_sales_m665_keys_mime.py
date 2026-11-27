"""M6-65 per-worker synthetic key rotation and no-send MIME-equivalence tests."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import email_outbox_service as EOS
import multi_sales_attachment_receipt_m643 as ATTACH
import multi_sales_mail_hub_keys_m665 as KEYS
import multi_sales_mail_hub_presend_m665 as PRESEND
import multi_sales_mail_hub_ledger_m664 as LEDGER
from test_multi_sales_m664_signed_handoff import SignedTwoLedgerTests


class KeyEpochAndMimeTests(unittest.TestCase):
    def setUp(self):
        fixture=SignedTwoLedgerTests(
            "test_three_accounts_independent_signed_receipts_and_no_smtp")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture

    def spec(self,i):
        return self.fx.fx.fx.spec(i)

    def submit_v2(self,i,*,keyring=None,inner=None):
        ring=keyring or KEYS.fixture_keyring(self.spec(i))
        inner=inner if inner is not None else self.fx.request(i)
        signed=ring.sign("request",{"m664":inner})
        return self.fx.fx.fx.fx._req(
            i,action="signed_handoff_v2",assertion=signed)

    def msg(self,i,*,attachments=()):
        spec=self.spec(i)
        email_id=self.fx.fx.eid(i)
        row=dict(self.fx.db.execute(
            "SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone())
        message=EmailMessage()
        message["From"]=spec.sender
        message["To"]=row["to_addr"]
        if row["cc"]:
            message["Cc"]=row["cc"]
        message["Subject"]=row["subject"]
        message["Message-ID"]=PRESEND.fictional_message_id(
            spec,email_id,self.fx.fx.hashes[email_id])
        if row["in_reply_to"]:
            message["In-Reply-To"]=row["in_reply_to"]
        refs=json.loads(row["references_json"] or "[]")
        if refs:
            message["References"]=" ".join(refs)
        message.set_content(row["body_text"] or "")
        if row["body_html"]:
            message.add_alternative(row["body_html"],subtype="html")
        for name,data in attachments:
            message.add_attachment(data,maintype="application",
                                   subtype="pdf",filename=name)
        return message,row

    def verify_mime(self,i,message,*,envelope=None):
        spec=self.spec(i)
        eid=self.fx.fx.eid(i)
        return PRESEND.check_physical_message(
            self.fx.fx.db,spec.queue_path,spec,eid,
            self.fx.fx.hashes[eid],message,spec.sender,
            envelope if envelope is not None else
            [f"buyer{i}@example.test"])

    def test_three_real_os_processes_support_account_isolated_v2(self):
        receipts=[]
        for i in range(3):
            value=self.submit_v2(i)
            ring=KEYS.fixture_keyring(self.spec(i))
            recovered=ring.verify(value,"receipt",new_operation=False)
            self.assertFalse(recovered["m664"]["can_send"])
            self.assertEqual(recovered["m664"]["state"],"queued")
            receipts.append(value)
        self.assertEqual(len({v["slot"] for v in receipts}),3)
        self.assertFalse(self.spec(0).sender==self.spec(1).sender)

    def test_cross_account_or_purpose_signature_fails_closed(self):
        ring0=KEYS.fixture_keyring(self.spec(0))
        ring1=KEYS.fixture_keyring(self.spec(1))
        signed=ring1.sign("request",{"m664":self.fx.request(1)})
        response=self.fx.fx.fx.fx._req(
            0,action="signed_handoff_v2",assertion=signed)
        self.assertFalse(response["ok"])
        with self.assertRaises(KEYS.KeyIsolationError):
            ring0.verify(signed,"request",new_operation=True)
        with self.assertRaises(KEYS.KeyIsolationError):
            ring1.verify(signed,"receipt",new_operation=True)

    def test_rotation_rejects_old_enqueues_but_verifies_old_receipt(self):
        spec=self.spec(0)
        old=KEYS.fixture_keyring(spec,active="e1",retire_old=False)
        current=KEYS.fixture_keyring(spec,active="e2",retire_old=True)
        signed=old.sign("request",{"m664":self.fx.request(0)})
        with self.assertRaises(KEYS.KeyIsolationError):
            current.verify(signed,"request",new_operation=True)
        self.assertFalse(self.fx.fx.fx.fx._req(
            0,action="signed_handoff_v2",assertion=signed)["ok"])
        archived=old.sign("receipt",{"synthetic":"queued"})
        result=current.verify(archived,"receipt",new_operation=False)
        self.assertEqual(result,{"synthetic":"queued"})
        tampered={**archived,"epoch":"e2"}
        with self.assertRaises(KEYS.KeyIsolationError):
            current.verify(tampered,"receipt",new_operation=False)

    def test_new_key_cannot_sign_as_different_account(self):
        spec0=self.spec(0)
        spec1=self.spec(1)
        epochs=[KEYS.KeyEpoch(spec1.slot,"e2",b"F"*32,True)]
        with self.assertRaises(KEYS.KeyIsolationError):
            KEYS.SyntheticAccountKeyring(spec0,epochs,"e2")

    def test_valid_frozen_mime_after_signed_enqueue_is_only_preflight(self):
        self.submit_v2(0)
        message,_=self.msg(0)
        report=self.verify_mime(0,message)
        self.assertTrue(report["physical_mime_equal"])
        self.assertEqual(report["durable_revision"],1)
        self.assertFalse(report["can_send"])
        self.assertFalse(report["real_network_used"])
        self.assertEqual(report["smtp_messages_sent"],0)

    def test_sender_cc_body_and_subject_tampering_are_rejected(self):
        self.submit_v2(1)
        good,_=self.msg(1)
        wrongs=[]
        altered=self.msg(1)[0]
        altered.replace_header("From","other@example.test")
        wrongs.append(altered)
        altered=self.msg(1)[0]
        altered["Cc"]="hidden@example.test"
        wrongs.append(altered)
        altered=self.msg(1)[0]
        altered.replace_header("Subject","Unapproved offer")
        wrongs.append(altered)
        altered=self.msg(1)[0]
        altered.get_body(preferencelist=("plain",)).set_content("Edited content")
        wrongs.append(altered)
        altered=self.msg(1)[0]
        altered["Bcc"]="private@example.test"
        wrongs.append(altered)
        altered=self.msg(1)[0]
        altered["X-Unauthorized-Transport"]="shadow"
        wrongs.append(altered)
        for msg in wrongs:
            with self.assertRaises(PRESEND.PhysicalProofError):
                self.verify_mime(1,msg)
        with self.assertRaises(PRESEND.PhysicalProofError):
            self.verify_mime(1,good,envelope=["stranger@example.test"])

    def test_in_reply_to_and_stable_message_id_cannot_drift(self):
        self.submit_v2(2)
        msg,_=self.msg(2)
        msg.replace_header("Message-ID","<new-thread@example.test>")
        with self.assertRaises(PRESEND.PhysicalProofError):
            self.verify_mime(2,msg)
        msg,_=self.msg(2)
        msg["In-Reply-To"]="<not-approved@example.test>"
        with self.assertRaises(PRESEND.PhysicalProofError):
            self.verify_mime(2,msg)

    def test_cancel_and_unknown_delivery_block_physical_preflight(self):
        self.submit_v2(0)
        msg,_=self.msg(0)
        self.fx.db.execute("""UPDATE personal_email_handoff_intents
            SET state='cancel_requested' WHERE email_id=?""",
            (self.fx.fx.eid(0),))
        self.fx.db.commit()
        self.fx.signed_ok(0,"cancel")
        with self.assertRaises(PRESEND.PhysicalProofError):
            self.verify_mime(0,msg)
        self.submit_v2(1)
        msg,_=self.msg(1)
        self.fx.db.execute("""UPDATE personal_email_handoff_intents
            SET state='delivery_unknown' WHERE email_id=?""",
            (self.fx.fx.eid(1),))
        self.fx.db.commit()
        self.fx.signed_ok(1,"uncertain")
        with self.assertRaises(PRESEND.PhysicalProofError):
            self.verify_mime(1,msg)

    def test_worker_crash_after_mime_proof_does_not_imply_delivery(self):
        self.submit_v2(2)
        msg,_=self.msg(2)
        self.assertTrue(self.verify_mime(2,msg)["physical_mime_equal"])
        spec=self.spec(2)
        worker=self.fx.supervisor.workers[spec.slot]
        worker.process.kill()
        worker.process.wait(timeout=4)
        self.fx.supervisor.start(spec.owner_user_id,spec.account_id)
        status=self.fx.signed_ok(2,"status")
        self.assertEqual(status["state"],"queued")
        self.assertFalse(status["delivery_confirmed"])
        self.assertFalse(status["can_send"])
        # The old MIME preflight was NOT a send grant and cannot be replayed
        # after the CRM ledger marks a delivery attempt as uncertain.
        self.fx.db.execute("""UPDATE personal_email_handoff_intents
            SET state='delivery_unknown' WHERE email_id=?""",
            (self.fx.fx.eid(2),))
        self.fx.db.commit()
        self.fx.signed_ok(2,"uncertain")
        with self.assertRaises(PRESEND.PhysicalProofError):
            self.verify_mime(2,msg)

    def test_final_mime_detects_revoked_approval(self):
        self.submit_v2(2)
        msg,_=self.msg(2)
        self.fx.db.execute("""UPDATE email_outbox
           SET approval_status='revoked' WHERE id=?""",(self.fx.fx.eid(2),))
        self.fx.db.commit()
        with self.assertRaises(PRESEND.PhysicalProofError):
            self.verify_mime(2,msg)

    def test_attachment_bytes_and_approval_receipt_are_immutable(self):
        spec=self.spec(0)
        eid=self.fx.fx.eid(0)
        with tempfile.TemporaryDirectory(prefix="m665_fixture_") as temp:
            root=Path(temp)/"employees"
            location=root/spec.owner_user_id/"attachments"
            location.mkdir(parents=True)
            path=location/"fictional-coa.pdf"
            data=b"%PDF-1.4\nFictional document\n%%EOF\n"
            path.write_bytes(data)
            with patch.object(ATTACH,"ROOT",root):
                ATTACH.install_for_synthetic_test(self.fx.db)
                self.fx.db.execute(
                    "UPDATE email_outbox SET attachments_json=? WHERE id=?",
                    (json.dumps([str(path)]),eid))
                row=dict(self.fx.db.execute(
                    "SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone())
                digest=EOS.compute_content_hash(row)
                self.fx.db.execute("""UPDATE email_outbox
                    SET content_hash=?,approved_content_hash=?
                    WHERE id=?""",(digest,digest,eid))
                self.fx.db.execute("""UPDATE personal_email_handoff_intents
                    SET approved_content_hash=? WHERE email_id=?""",(digest,eid))
                self.fx.fx.hashes[eid]=digest
                row=dict(self.fx.db.execute(
                    "SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone())
                ATTACH.freeze_after_human_approval(
                    self.fx.db,row,spec.owner_user_id)
                self.fx.db.commit()
                # The actual worker is intentionally isolated and does not
                # inherit our test-only attachment root override. For this
                # single binary fixture, invoke the same ledger contract
                # against its private SQLite directly without any network.
                with sqlite3.connect(spec.queue_path,isolation_level=None) as queue:
                    queued=LEDGER.handle(
                        queue,spec,self.fx.fx.db,self.fx.request(0))
                    self.assertEqual(queued["state"],"queued")
                msg,_=self.msg(0,attachments=[(path.name,data)])
                self.assertTrue(self.verify_mime(0,msg)["physical_mime_equal"])
                tampered,_=self.msg(0,attachments=[
                    (path.name,b"%PDF-1.4\nEdited\n%%EOF\n")])
                with self.assertRaises(PRESEND.PhysicalProofError):
                    self.verify_mime(0,tampered)
                path.write_bytes(b"%PDF-1.4\nFile replaced\n%%EOF\n")
                with self.assertRaises(PRESEND.PhysicalProofError):
                    self.verify_mime(0,msg)


if __name__=="__main__":
    unittest.main()
