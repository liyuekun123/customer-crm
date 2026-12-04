"""Tests for personal email signature UI routing and safe threaded-draft sync."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import db as DB
import email_outbox_service as EOS
import email_reply_builder as ERB
import email_signature_service as ESIG
import multi_sales_email_policy as MULTI_EMAIL
import multi_sales_identity as ID
import multi_sales_mailbox as MAIL
import multi_sales_sent_parent_proof as PARENT
import multi_sales_signature_settings as PERSONAL_SIG


class PersonalSignatureThreadSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "lanjing_sig_sync.db"
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        DB.init_db(self.conn)
        ID.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT OR IGNORE INTO crm_users(id,username,display_name,role,status,created_at)
               VALUES('usr_alex','alexli','Alex Li','admin','active','2026-11-01 09:00:00'),
                     ('usr_iris','iris@lanjingchemical.com','Iris Sun','sales','active','2026-11-01 09:00:00')"""
        )
        self.conn.execute(
            """INSERT OR IGNORE INTO channel_accounts(id,company_id,channel,address_normalized,
                   verification_status,enabled)
               VALUES('mail_alex_lanjing','LANJING','email','alex@lanjingchemical.com','verified',1),
                     ('mail_iris','LANJING','email','iris@lanjingchemical.com','verified',1)"""
        )
        self.conn.execute(
            """UPDATE channel_accounts SET verification_status='verified', enabled=1
               WHERE id IN ('mail_alex_lanjing','mail_iris')"""
        )
        self.conn.execute(
            """INSERT OR REPLACE INTO user_channel_bindings(user_id,account_id,permission,is_default,active)
               VALUES('usr_alex','mail_alex_lanjing','owner',1,1),
                     ('usr_iris','mail_iris','owner',1,1)"""
        )
        self.conn.execute(
            """INSERT OR REPLACE INTO mailbox_transport_profiles(
                   mailbox_account_id,provider_type,imap_host,imap_port,smtp_host,smtp_port,
                   transport_key,status,version)
               VALUES('mail_alex_lanjing','email_mcp','imap.hostinger.com',993,'smtp.hostinger.com',465,
                      'http://127.0.0.1:4193','ready',1),
                     ('mail_iris','email_mcp','imap.hostinger.com',993,'smtp.hostinger.com',465,
                      'http://127.0.0.1:4193','ready',1)"""
        )
        self.conn.execute(
            """INSERT INTO customers(id,name,status,owner_user_id)
               VALUES('CUS-A','Alpha Polymer','待跟进','usr_alex'),
                     ('CUS-I','Iris Buyer','待跟进','usr_iris')"""
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email)
               VALUES('CON-A','CUS-A','Buyer A','buyer@alpha.test'),
                     ('CON-I','CUS-I','Buyer I','buyer@iris.test')"""
        )
        self.old_alex_text = (
            "Alex Li \n"
            "Qingdao Lanjing Chemical Co., Ltd.\n"
            "Email: alex@lanjingchemical.com\n"
            "Tel: +86 13153268158\n"
            "Web: www.lanjingchemical.com"
        )
        self.old_alex_html = ESIG.render_signature_html(
            self.old_alex_text, True, logo_url=ESIG.LANJING_LOGO_URL
        )
        self.iris_text = (
            "Iris Sun\n"
            "Qingdao Lanjing Chemical Co., Ltd.\n"
            "Email: iris@lanjingchemical.com\n"
            "Tel: +86 13655325801\n"
            "Web: www.lanjingchemical.com"
        )
        self.iris_html = ESIG.render_signature_html(
            self.iris_text, True, logo_url=ESIG.LANJING_LOGO_URL
        )
        self.conn.execute(
            """INSERT INTO email_account_signatures(
                   account_id,signature_text,signature_html,show_logo,version,
                   updated_by_user_id,updated_at)
               VALUES('mail_alex_lanjing',?,?,1,1,'usr_alex','2026-11-07 23:39:24'),
                     ('mail_iris',?,?,1,1,'usr_iris','2026-11-07 23:39:24')""",
            (self.old_alex_text, self.old_alex_html, self.iris_text, self.iris_html),
        )
        self.conn.commit()
        self.alex_snap = MAIL.signature_snapshot(self.conn, "mail_alex_lanjing")
        self.iris_snap = MAIL.signature_snapshot(self.conn, "mail_iris")
        self.alex_mbx = MAIL.bound_mailbox(self.conn, "usr_alex", "mail_alex_lanjing", for_send=True)
        self.iris_mbx = MAIL.bound_mailbox(self.conn, "usr_iris", "mail_iris", for_send=True)
        self.alex_sender_hash = MAIL.sender_snapshot_hash(self.alex_mbx)
        self.iris_sender_hash = MAIL.sender_snapshot_hash(self.iris_mbx)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _insert_outbox(self, **fields):
        cols = list(fields.keys())
        qs = ",".join("?" for _ in cols)
        self.conn.execute(
            f"INSERT INTO email_outbox({','.join(cols)}) VALUES({qs})",
            [fields[c] for c in cols],
        )
        row = dict(
            self.conn.execute("SELECT * FROM email_outbox WHERE id=?", (fields["id"],)).fetchone()
        )
        digest = EOS.compute_content_hash(row)
        self.conn.execute(
            "UPDATE email_outbox SET content_hash=?, approved_content_hash=? WHERE id=?",
            (digest, digest if row["approval_status"] == "approved" else None, fields["id"]),
        )
        self.conn.commit()
        return dict(
            self.conn.execute("SELECT * FROM email_outbox WHERE id=?", (fields["id"],)).fetchone()
        )

    def test_sync_updates_non_threaded_and_threaded_drafts_preserving_quotes_and_headers(self):
        # 1) Sent parent email for outbound follow-up thread
        parent_mid = "<parent-sent-001@lanjingchemical.com>"
        parent_body = (
            "Dear Buyer A,\n\n"
            "We supply polymer antioxidants AO-1010 and AO-168 for PE and PP extrusion compounds.\n\n"
            "Best regards,\n\n"
            + self.old_alex_text
        )
        parent_html = (
            "<div>Dear Buyer A,<br><br>"
            "We supply polymer antioxidants AO-1010 and AO-168 for PE and PP extrusion compounds."
            "<br><br>Best regards,<br><br>"
            + self.old_alex_html
            + "</div>"
        )
        self._insert_outbox(
            id="EML-PARENT",
            customer_id="CUS-A",
            contact_id="CON-A",
            to_addr="buyer@alpha.test",
            subject="AO-1010 and AO-168 supply for PE and PP",
            body_text=parent_body,
            body_html=parent_html,
            references_json="[]",
            status="sent",
            approval_status="approved",
            smtp_status="sent",
            delivery_status="smtp_accepted_all",
            archive_status="archived",
            email_mcp_msgid=parent_mid,
            smtp_message_id=parent_mid,
            sent_at="2026-11-26 11:05:25",
            created_at="2026-11-25 10:00:00",
            sales_owner_user_id="usr_alex",
            mailbox_account_id="mail_alex_lanjing",
            sender_identity_hash=self.alex_sender_hash,
            signature_snapshot_hash=self.alex_snap["snapshot_hash"],
        )

        # 2) Non-threaded active awaiting_approval draft for Alex
        plain_first = (
            "Dear Buyer A,\n\n"
            "Sharing our antioxidant range for your film compounds.\n\n"
            "Best regards,\n\n"
            + self.old_alex_text
        )
        html_first = (
            "Dear Buyer A,<br><br>"
            "Sharing our antioxidant range for your film compounds.<br><br>"
            "Best regards,<br><br>"
            + self.old_alex_html
        )
        self._insert_outbox(
            id="EML-FIRST",
            customer_id="CUS-A",
            contact_id="CON-A",
            to_addr="buyer@alpha.test",
            subject="Polymer additives supply",
            body_text=plain_first,
            body_html=html_first,
            references_json="[]",
            status="awaiting_approval",
            approval_status="awaiting_approval",
            created_at="2026-12-03 10:00:00",
            sales_owner_user_id="usr_alex",
            mailbox_account_id="mail_alex_lanjing",
            sender_identity_hash=self.alex_sender_hash,
            signature_snapshot_hash=self.alex_snap["snapshot_hash"],
        )

        # 3) Threaded outbound follow-up draft for Alex (quoted HTML ALSO contains old_alex_html!)
        quoted_text = (
            "------------------ Original Message ------------------\n"
            "From: Alex Li <alex@lanjingchemical.com>\n"
            "Date: 2026-11-26 11:05:25\n"
            "To: buyer@alpha.test\n"
            "Subject: AO-1010 and AO-168 supply for PE and PP\n\n"
            + "\n".join(f"> {line}" if line else ">" for line in parent_body.splitlines())
            + "\n"
        )
        quoted_html = (
            '<br><div class="gmail_quote" style="margin-top:16px">'
            "<div>Alex Li wrote on Nov 26, 2026:</div>"
            '<blockquote style="margin:0 0 0 .8ex;border-left:1px solid #ccc;padding-left:1ex">'
            + parent_html
            + "</blockquote></div>"
        )
        thread_plain = (
            "Dear Buyer A,\n\n"
            "Following up briefly on AO-1010 and AO-168 for your PE/PP lines.\n\n"
            "Best regards,\n\n"
            + self.old_alex_text
            + "\n\n"
            + quoted_text
        )
        thread_html = (
            "<div>Dear Buyer A,<br><br>"
            "Following up briefly on AO-1010 and AO-168 for your PE/PP lines.<br><br>"
            "Best regards,<br><br>"
            + self.old_alex_html
            + "</div>"
            + quoted_html
        )
        self._insert_outbox(
            id="EML-FOLLOWUP",
            customer_id="CUS-A",
            contact_id="CON-A",
            to_addr="buyer@alpha.test",
            subject="Re: AO-1010 and AO-168 supply for PE and PP",
            body_text=thread_plain,
            body_html=thread_html,
            in_reply_to=parent_mid,
            references_json=json.dumps([parent_mid]),
            status="awaiting_approval",
            approval_status="awaiting_approval",
            created_at="2026-12-03 11:00:00",
            sales_owner_user_id="usr_alex",
            mailbox_account_id="mail_alex_lanjing",
            sender_identity_hash=self.alex_sender_hash,
            signature_snapshot_hash=self.alex_snap["snapshot_hash"],
        )

        # 4) Threaded inbound reply draft for Alex
        inbound_mid = "<buyer-reply-001@alpha.test>"
        self.conn.execute(
            """INSERT INTO email_inbound(
                   id,customer_id,contact_id,mailbox_account_id,imap_folder,imap_uid,kind,match_status,message_id,
                   from_name,from_addr,to_json,subject,body_text,received_at_bj)
               VALUES('INB-1','CUS-A','CON-A','mail_alex_lanjing','INBOX',101,'reply','matched',?,
                      'Buyer A','buyer@alpha.test','["alex@lanjingchemical.com"]',
                      'Re: AO-1010 inquiry',
                      'Please share TDS and MOQ for AO-1010 granules.',
                      '2026-12-02 15:00:00')""",
            (inbound_mid,),
        )
        inb_row = dict(self.conn.execute("SELECT * FROM email_inbound WHERE id='INB-1'").fetchone())
        reply_plain = ERB.build_reply_body(
            "Dear Buyer A,\n\nAttached is our AO-1010 TDS; MOQ is 500 kg.",
            inb_row,
            signature_text=self.old_alex_text,
        )
        reply_html = ERB.build_reply_html(
            "Dear Buyer A,\n\nAttached is our AO-1010 TDS; MOQ is 500 kg.",
            inb_row,
            signature_text=self.old_alex_text,
            signature_html=self.old_alex_html,
        )
        self._insert_outbox(
            id="EML-REPLY",
            customer_id="CUS-A",
            contact_id="CON-A",
            reply_to_inbound_id="INB-1",
            to_addr="buyer@alpha.test",
            subject="Re: AO-1010 inquiry",
            body_text=reply_plain,
            body_html=reply_html,
            in_reply_to=inbound_mid,
            references_json=json.dumps([inbound_mid]),
            status="awaiting_approval",
            approval_status="awaiting_approval",
            created_at="2026-12-03 12:00:00",
            sales_owner_user_id="usr_alex",
            mailbox_account_id="mail_alex_lanjing",
            sender_identity_hash=self.alex_sender_hash,
            signature_snapshot_hash=self.alex_snap["snapshot_hash"],
        )

        # 5) Corrupted threaded draft missing HTML quote -> must be skipped!
        broken_before = self._insert_outbox(
            id="EML-BROKEN-TH",
            customer_id="CUS-A",
            contact_id="CON-A",
            to_addr="buyer@alpha.test",
            subject="Re: AO-1010 and AO-168 supply for PE and PP",
            body_text=thread_plain,
            body_html="<div>Missing html quote" + self.old_alex_html + "</div>",
            in_reply_to=parent_mid,
            references_json=json.dumps([parent_mid]),
            status="awaiting_approval",
            approval_status="awaiting_approval",
            created_at="2026-12-03 12:30:00",
            sales_owner_user_id="usr_alex",
            mailbox_account_id="mail_alex_lanjing",
            sender_identity_hash=self.alex_sender_hash,
            signature_snapshot_hash=self.alex_snap["snapshot_hash"],
        )

        # 6) Scheduled threaded draft -> must stay immutable!
        scheduled_before = self._insert_outbox(
            id="EML-SCHED",
            customer_id="CUS-A",
            contact_id="CON-A",
            to_addr="buyer@alpha.test",
            subject="Re: AO-1010 and AO-168 supply for PE and PP",
            body_text=thread_plain,
            body_html=thread_html,
            in_reply_to=parent_mid,
            references_json=json.dumps([parent_mid]),
            status="scheduled",
            approval_status="approved",
            scheduled_at="2026-12-04 10:00:00",
            email_mcp_msgid="<sched-001@lanjingchemical.com>",
            transport_job_account_id="mail_alex_lanjing",
            created_at="2026-12-03 13:00:00",
            sales_owner_user_id="usr_alex",
            mailbox_account_id="mail_alex_lanjing",
            sender_identity_hash=self.alex_sender_hash,
            signature_snapshot_hash=self.alex_snap["snapshot_hash"],
        )

        # 7) Iris draft -> must NEVER be touched by Alex saving his signature!
        iris_before = self._insert_outbox(
            id="EML-IRIS",
            customer_id="CUS-I",
            contact_id="CON-I",
            to_addr="buyer@iris.test",
            subject="Iris intro",
            body_text="Dear Buyer I,\n\nBest regards,\n\n" + self.iris_text,
            body_html="Dear Buyer I,<br><br>Best regards,<br><br>" + self.iris_html,
            references_json="[]",
            status="awaiting_approval",
            approval_status="awaiting_approval",
            created_at="2026-12-03 13:00:00",
            sales_owner_user_id="usr_iris",
            mailbox_account_id="mail_iris",
            sender_identity_hash=self.iris_sender_hash,
            signature_snapshot_hash=self.iris_snap["snapshot_hash"],
        )

        # Verify parent proof passes before signature save
        before_followup = dict(
            self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FOLLOWUP'").fetchone()
        )
        self.assertIsNotNone(PARENT.exact_parent(self.conn, before_followup))

        new_alex_text = (
            "Alex Li | Sales Director\n"
            "Qingdao Lanjing Chemical Co., Ltd.\n"
            "Email: alex@lanjingchemical.com\n"
            "Tel: +86 131-5326-8158\n"
            "Web: www.lanjingchemical.com"
        )
        result = PERSONAL_SIG.save(
            self.conn,
            "usr_alex",
            "mail_alex_lanjing",
            signature_text=new_alex_text,
            show_logo=True,
        )
        self.conn.commit()

        self.assertTrue(result["changed"])
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["drafts_restyled"], 3)
        self.assertEqual(result["threaded_drafts_restyled"], 2)

        new_snap = MAIL.signature_snapshot(self.conn, "mail_alex_lanjing")
        self.assertIn("Alex Li | Sales Director", new_snap["signature_text"])
        self.assertIn("Alex Li | Sales Director", new_snap["signature_html"])

        # Check EML-FIRST (non-threaded)
        first = dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FIRST'").fetchone())
        self.assertEqual(first["signature_snapshot_hash"], new_snap["snapshot_hash"])
        self.assertEqual(first["content_hash"], EOS.compute_content_hash(first))
        self.assertTrue(first["body_text"].endswith("\n\n" + new_alex_text))
        self.assertIn(new_snap["signature_html"], first["body_html"])
        self.assertTrue(EOS.signature_payload_consistent(first, self.conn))
        self.assertEqual(EOS.outbound_closing_errors(first, self.conn), [])
        self.assertEqual(MULTI_EMAIL.approval_identity_errors(self.conn, first), [])

        # Check EML-FOLLOWUP (threaded outbound follow-up)
        followup = dict(
            self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FOLLOWUP'").fetchone()
        )
        self.assertEqual(followup["signature_snapshot_hash"], new_snap["snapshot_hash"])
        self.assertEqual(followup["content_hash"], EOS.compute_content_hash(followup))
        self.assertEqual(followup["in_reply_to"], parent_mid)
        self.assertEqual(followup["references_json"], json.dumps([parent_mid]))
        # Authored signature updated, quoted parent untouched byte-for-byte!
        head_t, tail_t = followup["body_text"].split(
            "------------------ Original Message ------------------", 1
        )
        self.assertTrue(head_t.rstrip().endswith("\n\n" + new_alex_text))
        self.assertEqual(
            "------------------ Original Message ------------------" + tail_t,
            quoted_text,
        )
        self.assertIn(self.old_alex_html, quoted_html)
        self.assertTrue(followup["body_html"].endswith(quoted_html))
        self.assertEqual(followup["body_html"].count(new_snap["signature_html"]), 1)
        self.assertEqual(followup["body_html"].count(self.old_alex_html), 1)  # only inside quote!
        self.assertIsNotNone(PARENT.exact_parent(self.conn, followup))
        self.assertTrue(EOS.signature_payload_consistent(followup, self.conn))
        self.assertEqual(EOS.outbound_closing_errors(followup, self.conn), [])
        self.assertEqual(MULTI_EMAIL.approval_identity_errors(self.conn, followup), [])

        # Check EML-REPLY (threaded inbound reply)
        reply = dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-REPLY'").fetchone())
        self.assertEqual(reply["signature_snapshot_hash"], new_snap["snapshot_hash"])
        self.assertEqual(reply["content_hash"], EOS.compute_content_hash(reply))
        self.assertEqual(reply["in_reply_to"], inbound_mid)
        self.assertTrue(ERB.has_matching_parent_quote(reply["body_text"], reply["body_html"], inb_row))
        self.assertEqual(
            reply["body_text"].split("------------------ Original Message ------------------", 1)[1],
            reply_plain.split("------------------ Original Message ------------------", 1)[1],
        )
        self.assertTrue(EOS.signature_payload_consistent(reply, self.conn))
        self.assertEqual(EOS.outbound_closing_errors(reply, self.conn), [])
        self.assertEqual(MULTI_EMAIL.approval_identity_errors(self.conn, reply), [])

        # Untouched rows: broken thread, scheduled, Iris
        self.assertEqual(
            dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-BROKEN-TH'").fetchone()),
            broken_before,
        )
        self.assertEqual(
            dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-SCHED'").fetchone()),
            scheduled_before,
        )
        self.assertEqual(
            dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-IRIS'").fetchone()),
            iris_before,
        )

        # Idempotent repeat save changes 0 drafts
        replay = PERSONAL_SIG.save(
            self.conn,
            "usr_alex",
            "mail_alex_lanjing",
            signature_text=new_alex_text,
            show_logo=True,
        )
        self.assertFalse(replay["changed"])
        self.assertEqual(replay["drafts_restyled"], 0)
        self.assertEqual(replay["threaded_drafts_restyled"], 0)

    def test_native_admin_personal_signature_routes_and_session_flag(self):
        import multi_sales_native_asgi_m640 as GATE

        alex = {"id": "usr_alex", "username": "alexli", "role": "admin", "status": "active"}
        env = {
            "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED": "1",
            "LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED": "1",
        }
        with patch.dict(os.environ, env):
            for method, path in (
                ("GET", "/api/email-accounts/mine"),
                ("GET", "/api/email-accounts/mail_alex_lanjing/signature"),
                ("POST", "/api/email-accounts/mail_alex_lanjing/signature/preview"),
                ("PUT", "/api/email-accounts/mail_alex_lanjing/signature"),
                ("GET", "/api/email-accounts/mail_alex_lanjing/commissioning-dossier"),
                ("GET", "/api/email-inbound/assigned"),
                ("GET", "/api/email-inbound/transfer-users"),
            ):
                choice = GATE._admin_personal_route(
                    str(self.db_path), alex, {"method": method, "path": path}
                )
                self.assertEqual(choice, "scoped", f"{method} {path}")
            # Cross-employee mailbox stays strictly denied
            self.assertEqual(
                GATE._admin_personal_route(
                    str(self.db_path),
                    alex,
                    {"method": "PUT", "path": "/api/email-accounts/mail_iris/signature"},
                ),
                "deny",
            )

    def test_older_or_reformatted_same_owner_signature_passes_while_cross_employee_blocked(self):
        # Create an approved/scheduled email using Alex's v1 signature, then upgrade Alex to v2
        old_plain = "Dear Buyer A,\n\nQuick note.\n\nBest regards,\n\n" + self.old_alex_text
        old_html = "<div>Dear Buyer A,<br><br>Quick note.<br><br>Best regards,<br><br>" + self.old_alex_html + "</div>"
        sched = self._insert_outbox(
            id="EML-SCHED-V1",
            customer_id="CUS-A",
            contact_id="CON-A",
            to_addr="buyer@alpha.test",
            subject="Polymer additives",
            body_text=old_plain,
            body_html=old_html,
            references_json="[]",
            status="scheduled",
            approval_status="approved",
            scheduled_at="2026-12-07 13:00:00",
            email_mcp_msgid="<sched-v1@lanjingchemical.com>",
            transport_job_account_id="mail_alex_lanjing",
            created_at="2026-12-03 10:00:00",
            sales_owner_user_id="usr_alex",
            mailbox_account_id="mail_alex_lanjing",
            sender_identity_hash=self.alex_sender_hash,
            signature_snapshot_hash=self.alex_snap["snapshot_hash"],
        )
        # Upgrade Alex to v2 signature (different title/phone/hash)
        PERSONAL_SIG.save(
            self.conn,
            "usr_alex",
            "mail_alex_lanjing",
            signature_text=(
                "Alex Li | Sales Director\n"
                "Qingdao Lanjing Chemical Co., Ltd.\n"
                "Email: alex@lanjingchemical.com\n"
                "Tel: +86 131-5326-8158\n"
                "Web: www.lanjingchemical.com"
            ),
            show_logo=True,
        )
        self.conn.commit()
        # Same-owner v1 scheduled email MUST still pass validate_outbox_account & approval/closing gates
        mbx = MAIL.validate_outbox_account(self.conn, sched)
        self.assertEqual(mbx["address_normalized"], "alex@lanjingchemical.com")
        self.assertEqual(MULTI_EMAIL.approval_identity_errors(self.conn, sched), [])
        self.assertTrue(EOS.signature_payload_consistent(sched, self.conn))
        self.assertEqual(EOS.outbound_closing_errors(sched, self.conn), [])

        # Cross-employee signature (Iris email inside Alex's mailbox draft) MUST fail closed!
        cross = {
            **sched,
            "body_text": "Dear Buyer A,\n\nBest regards,\n\n" + self.iris_text,
            "body_html": "<div>Dear Buyer A,<br><br>Best regards,<br><br>" + self.iris_html + "</div>",
        }
        with self.assertRaises(MAIL.MailboxIdentityError):
            MAIL.validate_outbox_account(self.conn, cross)
        self.assertTrue(MULTI_EMAIL.approval_identity_errors(self.conn, cross))


if __name__ == "__main__":
    unittest.main()
