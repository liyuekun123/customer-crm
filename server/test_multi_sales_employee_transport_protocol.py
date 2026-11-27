"""Purely synthetic account-bound control plane tests; no network or SMTP."""
import copy
import json
import sqlite3
import unittest

import multi_sales_employee_transport_protocol as P
from test_multi_sales_generic_dispatch_proof_m699 import GenericEmployeeProofTests


class EmployeeMailProtocolTests(unittest.TestCase):
    ROOT=b"synthetic-only-per-account-root-key-0123456789-abcdef"

    def setUp(self):
        fixture=GenericEmployeeProofTests(
            "test_real_approval_proof_accepts_two_employee_identities_same_policy")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.c=fixture.c
        self.identity=P.Identity(fixture.owner,fixture.mailbox,
                                 fixture.sender,fixture.endpoint)
        self.other=P.Identity("usr_unrelated","mail_unrelated",
                              "unrelated@lanjingchemical.com",
                              "http://127.0.0.1:4201")
        self.payload=copy.deepcopy(fixture.request)
        self.email_id=fixture.data["id"]
        self.ts=1793670000

    def wire(self,operation="enqueue",payload=None,identity=None,*,actor=None):
        identity=identity or self.identity
        data=P.envelope(identity,operation,self.email_id,
                        copy.deepcopy(self.payload) if payload is None else payload)
        body=P.canonical(data,identity)
        path=P.target(identity,operation,self.email_id)
        method="GET" if operation=="receipt" else "POST"
        if method=="GET":body=b""
        headers=P.signed_headers(identity,method,path,actor or identity.owner_user_id,
                                 body,self.ROOT,timestamp=self.ts)
        return identity,method,path,headers,body

    def verify(self,wire,identity=None,*,now=None):
        ident,method,path,head,body=wire
        return P.verify(identity or ident,method,path,head,body,self.ROOT,
                        now=self.ts if now is None else now)

    def handoff(self,*,state="in_flight"):
        self.c.execute("""INSERT INTO personal_email_handoff_intents
            (email_id,sales_owner_user_id,mailbox_account_id,approved_content_hash,
             send_at_beijing,state,created_at,changed_at)
            VALUES(?,?,?,?,?,?,'2026-11-03 09:00:00','2026-11-03 09:00:00')""",
            (self.email_id,self.fx.owner,self.fx.mailbox,
             self.payload["request_hash"],self.payload["send_at_beijing"],state))
        self.c.commit()

    def test_scheduled_employee_exact_signature_and_current_live_approval(self):
        self.handoff()
        wire=self.wire()
        verified=self.verify(wire)
        self.assertEqual(verified["operation"],"enqueue")
        proof=P.authorize_live(self.fx.fx.path,
                               self.identity,verified)
        self.assertEqual(proof["approved_content_hash"],self.payload["request_hash"])
        self.assertEqual(proof["mailbox_account_id"],self.fx.mailbox)
        self.assertFalse(proof["allowed_to_send"])
        self.assertTrue(proof["requires_physical_smtp_proof"])

    def test_cross_account_cross_owner_and_wrong_endpoint_replay_rejected(self):
        wire=self.wire()
        for other in (self.other,
                      P.Identity(self.identity.owner_user_id,self.identity.mailbox_account_id,
                                 self.identity.sender,"http://127.0.0.1:4205")):
            with self.subTest(other=other):
                with self.assertRaises(P.ControlAuthError):
                    self.verify(wire,other)
        headers=dict(wire[3]);headers[P.HEADERS[0]]=self.other.owner_user_id
        with self.assertRaises(P.ControlAuthError):
            P.verify(self.identity,wire[1],wire[2],headers,wire[4],self.ROOT,now=self.ts)

    def test_body_tamper_rejected_even_if_sender_header_preserved(self):
        wire=self.wire()
        altered=wire[4].replace(b"Hello second buyer",b"Altered buyer text")
        with self.assertRaises(P.ControlAuthError):
            P.verify(self.identity,wire[1],wire[2],wire[3],altered,self.ROOT,now=self.ts)
        # Even an actor who can sign a different body cannot turn an
        # altered approved draft into a currently approved SMTP dispatch.
        self.handoff()
        headers=P.signed_headers(self.identity,wire[1],wire[2],
                                 self.identity.owner_user_id,altered,self.ROOT,
                                 timestamp=self.ts)
        verified=P.verify(self.identity,wire[1],wire[2],headers,
                          altered,self.ROOT,now=self.ts)
        with self.assertRaises(P.ControlAuthError):
            P.authorize_current(self.c,self.identity,verified)

    def test_old_timestamp_and_truncated_key_rejected(self):
        wire=self.wire()
        with self.assertRaises(P.ControlAuthError):
            self.verify(wire,now=self.ts+31)
        with self.assertRaises(P.ControlAuthError):
            P.signed_headers(self.identity,wire[1],wire[2],
                             self.identity.owner_user_id,wire[4],b"tiny",
                             timestamp=self.ts)

    def test_only_explicit_unified_4193_and_employee_ports_are_valid(self):
        for port in (4180,4192,4216,9999):
            with self.subTest(port=port):
                other=P.Identity(self.identity.owner_user_id,self.identity.mailbox_account_id,
                                 self.identity.sender,f"http://127.0.0.1:{port}")
                with self.assertRaises(P.ControlAuthError):
                    P.target(other,"enqueue",self.email_id)
        # M3 now routes individually bound employee channels through 4193;
        # merely picking the new port does not authorize an old 4200 mailbox.
        unified=P.Identity(self.identity.owner_user_id,
                           self.identity.mailbox_account_id,
                           self.identity.sender,'http://127.0.0.1:4193')
        self.assertIn('/enqueue/',P.target(unified,'enqueue',self.email_id))
        self.handoff()
        payload=P.envelope(unified,'enqueue',self.email_id,self.payload)
        wire=P.canonical(payload,unified)
        path=P.target(unified,'enqueue',self.email_id)
        headers=P.signed_headers(unified,'POST',path,
            unified.owner_user_id,wire,self.ROOT,timestamp=self.ts)
        signed=P.verify(unified,'POST',path,headers,wire,self.ROOT,now=self.ts)
        with self.assertRaises(P.ControlAuthError):
            P.authorize_current(self.c,unified,signed)
        with self.assertRaises(P.ControlAuthError):
            P.target(P.Identity(self.identity.owner_user_id,self.identity.mailbox_account_id,
                                self.identity.sender,"http://evil.example:4200"),
                     "enqueue",self.email_id)

    def test_sender_and_original_approval_hash_cannot_change_in_envelope(self):
        for bad in ({**self.payload,"expected_sender":"iris@lanjingchemical.com"},
                    {**self.payload,"approved":False},
                    {**self.payload,"request_hash":"bad"},
                    {**self.payload,"attachments":"[]"}):
            with self.assertRaises(P.ControlAuthError):
                P.envelope(self.identity,"enqueue",self.email_id,bad)
        with self.assertRaises(P.ControlAuthError):
            P.envelope(self.identity,"immediate",self.email_id,self.payload)

    def test_no_handoff_or_revoked_approval_denies_worker(self):
        verified=self.verify(self.wire())
        with self.assertRaisesRegex(P.ControlAuthError,"handoff"):
            P.authorize_current(self.c,self.identity,verified)
        self.handoff()
        self.c.execute("UPDATE email_outbox SET approval_status='revoked' WHERE id=?",
                       (self.email_id,))
        self.c.commit()
        with self.assertRaisesRegex(P.ControlAuthError,"approved source"):
            P.authorize_current(self.c,self.identity,verified)

    def test_previously_consumed_intent_is_never_sent_again(self):
        self.handoff(state="accepted")
        verified=self.verify(self.wire())
        with self.assertRaisesRegex(P.ControlAuthError,"handoff"):
            P.authorize_current(self.c,self.identity,verified)
        self.c.execute("UPDATE personal_email_handoff_intents SET state='needs_reconcile' "
                       "WHERE email_id=?",(self.email_id,))
        self.c.commit()
        with self.assertRaises(P.ControlAuthError):
            P.authorize_current(self.c,self.identity,verified)

    def test_sender_transfer_or_transport_mismatch_revokes_approval_authority(self):
        self.handoff()
        verified=self.verify(self.wire())
        self.c.execute("""UPDATE mailbox_transport_profiles SET transport_key=?
                          WHERE mailbox_account_id=?""",
                       ("http://127.0.0.1:4205",self.identity.mailbox_account_id))
        self.c.commit()
        with self.assertRaisesRegex(P.ControlAuthError,"endpoint mismatch"):
            P.authorize_current(self.c,self.identity,verified)

    def test_receipt_read_only_signed_and_not_dispatch_authority(self):
        ident,method,path,head,body=self.wire("receipt",{})
        verified=self.verify((ident,method,path,head,body))
        self.assertEqual(verified["operation"],"receipt")
        self.assertFalse(P.authorize_current(self.c,self.identity,verified)["allowed_to_send"])
        with self.assertRaises(P.ControlAuthError):
            P.verify(ident,"POST",path,head,b"",self.ROOT,now=self.ts)
        with self.assertRaises(P.ControlAuthError):
            P.signed_headers(ident,"GET",path,ident.owner_user_id,b"evil",
                             self.ROOT,timestamp=self.ts)

    def test_cancel_requires_matching_single_use_accepted_id(self):
        self.handoff(state="cancel_requested")
        self.c.execute("""UPDATE personal_email_handoff_intents
                          SET remote_msgid='<synthetic-msgid@example.test>'
                          WHERE email_id=?""",(self.email_id,))
        self.c.commit()
        payload={"external_id":self.email_id,
                 "request_hash":self.payload["request_hash"],
                 "remote_msgid":"<synthetic-msgid@example.test>"}
        verified=self.verify(self.wire("cancel",payload))
        self.assertFalse(P.authorize_current(self.c,self.identity,verified)["allowed_to_send"])
        changed=dict(payload,remote_msgid="<wrong@example.test>")
        with self.assertRaisesRegex(P.ControlAuthError,"exact accepted"):
            P.authorize_current(self.c,self.identity,
                                self.verify(self.wire("cancel",changed)))

    def test_suspended_employee_cannot_read_receipt_or_cancel_send(self):
        self.handoff(state="cancel_requested")
        self.c.execute("""UPDATE personal_email_handoff_intents
                          SET remote_msgid='<synthetic-msgid@example.test>'
                          WHERE email_id=?""",(self.email_id,))
        self.c.execute("UPDATE crm_users SET status='suspended' WHERE id=?",
                       (self.identity.owner_user_id,))
        self.c.commit()
        receipt=self.verify(self.wire("receipt",{}))
        with self.assertRaisesRegex(P.ControlAuthError,"not active"):
            P.authorize_current(self.c,self.identity,receipt)
        cancel=self.verify(self.wire("cancel",{
            "external_id":self.email_id,
            "request_hash":self.payload["request_hash"],
            "remote_msgid":"<synthetic-msgid@example.test>"}))
        with self.assertRaises(P.ControlAuthError):
            P.authorize_current(self.c,self.identity,cancel)

    def test_immediate_requires_original_inbound_and_one_use_intent(self):
        immediate=dict(self.payload,send_at_beijing="")
        self.c.execute("""UPDATE email_outbox SET send_at_beijing=NULL
                          WHERE id=?""",(self.email_id,))
        self.c.commit()
        valid=self.verify(self.wire("immediate",immediate))
        with self.assertRaisesRegex(P.ControlAuthError,"real parent inbound"):
            P.authorize_current(self.c,self.identity,valid)

    def test_incomplete_envelope_and_unknown_action_rejected(self):
        self.assertRaises(P.ControlAuthError,P.target,self.identity,"send",self.email_id)
        data=P.envelope(self.identity,"enqueue",self.email_id,self.payload)
        with self.assertRaises(P.ControlAuthError):
            P.canonical({**data,"owner_user_id":self.other.owner_user_id},self.identity)
        with self.assertRaises(P.ControlAuthError):
            P.canonical({**data,"unexpected":"test"},self.identity)
        with self.assertRaises(P.ControlAuthError):
            P.envelope(self.identity,"enqueue",self.email_id,dict(self.payload,unknown="x"))

    def test_generic_physical_smtp_guard_requires_private_v2_queue_and_live_approval(self):
        import os
        import tempfile
        from pathlib import Path
        from email.message import EmailMessage
        import multi_sales_iris_dispatch_proof as PROOF
        import multi_sales_mail_hub_m658 as HUB
        import multi_sales_mail_hub_runtime_m659 as RUNTIME
        slot=HUB._slot(self.identity.mailbox_account_id,self.identity.sender)
        with tempfile.TemporaryDirectory(prefix="synthetic_employee_queue_") as tmp:
            folder=Path(tmp)/RUNTIME.ROOT_NAME/slot
            folder.mkdir(parents=True,mode=0o700)
            folder.parent.chmod(0o700)
            path=folder/RUNTIME.QUEUE_FILE
            msg=EmailMessage()
            msg["From"]="Synthetic Second Staff <"+self.identity.sender+">"
            msg["To"]=self.payload["to"]
            msg["Subject"]=self.payload["subject"]
            msg["Message-ID"]="<synthetic-employee-physical@example.test>"
            msg.set_content(self.payload["body"])
            msg.add_alternative(self.payload["html"],subtype="html")
            with sqlite3.connect(path) as db:
                db.execute("""CREATE TABLE m673_queue_identity(
                    slot TEXT,account_id TEXT,owner_user_id TEXT,sender TEXT,
                    dispatch_enabled INTEGER,schema_version INTEGER)""")
                db.execute("""INSERT INTO m673_queue_identity VALUES(?,?,?,?,0,1)""",
                    (slot,self.identity.mailbox_account_id,
                     self.identity.owner_user_id,self.identity.sender))
                db.execute("""CREATE TABLE outbox(
                    smtp_message_id TEXT,external_id TEXT,mode TEXT,request_hash TEXT,
                    status TEXT,to_addr TEXT,cc TEXT,subject TEXT,body TEXT,html TEXT,
                    attachments TEXT,in_reply_to TEXT,references_json TEXT,
                    send_at_cst TEXT)""")
                db.execute("""INSERT INTO outbox VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (str(msg["Message-ID"]),self.email_id,"scheduled",
                     self.payload["request_hash"],"sending",self.payload["to"],
                     self.payload["cc"],self.payload["subject"],
                     self.payload["body"],self.payload["html"],"[]",
                     self.payload["in_reply_to"],"[]",
                     self.payload["send_at_beijing"]))
            path.chmod(0o600)
            with self.assertRaisesRegex(PROOF.ApprovalProofError,"not independently commissioned"):
                PROOF.verify_physical_send(self.fx.fx.path,path,msg,
                                           employee_identity=self.identity)
            # Synthetic future v2 queue only. No worker, SMTP or Keychain.
            with sqlite3.connect(path) as db:
                db.execute("UPDATE m673_queue_identity SET dispatch_enabled=1,"
                           "schema_version=2")
            path.chmod(0o644)
            with self.assertRaisesRegex(PROOF.ApprovalProofError,"permissions unsafe"):
                PROOF.verify_physical_send(self.fx.fx.path,path,msg,
                                           employee_identity=self.identity)
            path.chmod(0o600)
            proof=PROOF.verify_physical_send(self.fx.fx.path,path,msg,
                                              employee_identity=self.identity)
            self.assertEqual(proof["sender"],self.identity.sender)
            self.assertEqual(proof["worker_endpoint"],self.identity.endpoint)
            self.assertEqual(proof["mailbox_account_id"],
                             self.identity.mailbox_account_id)
            altered=EmailMessage()
            altered["From"]=str(msg["From"])
            altered["To"]=self.payload["to"]
            altered["Subject"]="Tampered sender-subject"
            altered["Message-ID"]=str(msg["Message-ID"])
            altered.set_content(self.payload["body"])
            altered.add_alternative(self.payload["html"],subtype="html")
            with self.assertRaises(PROOF.ApprovalProofError):
                PROOF.verify_physical_send(self.fx.fx.path,path,altered,
                                           employee_identity=self.identity)
            self.c.execute("""UPDATE email_outbox SET approved_content_hash=NULL
                WHERE id=?""",(self.email_id,))
            self.c.commit()
            with self.assertRaises(PROOF.ApprovalProofError):
                PROOF.verify_physical_send(self.fx.fx.path,path,msg,
                                           employee_identity=self.identity)

    def test_generic_physical_smtp_guard_rejects_wrong_private_queue_location(self):
        from email.message import EmailMessage
        import multi_sales_iris_dispatch_proof as PROOF
        fake=EmailMessage()
        fake["From"]=self.identity.sender
        fake["Message-ID"]="<synthetic@example.test>"
        fake.set_content("synthetic")
        with self.assertRaisesRegex(PROOF.ApprovalProofError,
                                    "isolated account storage"):
            PROOF.verify_physical_send(
                self.fx.fx.path,self.fx.fx.path.parent/"iris_email_outbox.db",
                fake,employee_identity=self.identity)

    def test_forged_signed_body_for_third_sender_cannot_consume_second_approval(self):
        # Even knowing the mock signing root isn't sufficient; SQL identity
        # and approval state are validated against the actual mailbox record.
        forged=dict(self.payload,expected_sender=self.other.sender)
        envelope=P.envelope(self.other,"enqueue",self.email_id,forged)
        encoded=P.canonical(envelope,self.other)
        route=P.target(self.other,"enqueue",self.email_id)
        head=P.signed_headers(self.other,"POST",route,self.other.owner_user_id,
                              encoded,self.ROOT,timestamp=self.ts)
        verified=P.verify(self.other,"POST",route,head,encoded,self.ROOT,now=self.ts)
        with self.assertRaisesRegex(P.ControlAuthError,"single verified"):
            P.authorize_current(self.c,self.other,verified)


if __name__=="__main__":
    unittest.main()
