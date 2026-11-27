"""Synthetic RFC-thread consistency and safe unapproved-draft repair."""
import os
import tempfile
import unittest
import json
from unittest.mock import patch
import db
import email_followup_service as EFS
import email_outbox_service as EOS
import email_reply_builder as ERB
import router_email as RE


class QuoteFollowupThreadRepairTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(suffix=".db",prefix="synthetic-quote-thread-")
        os.close(fd)
        self.addCleanup(lambda:os.path.exists(self.path) and os.unlink(self.path))
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("""INSERT INTO customers(
          id,name,status,created_at,updated_at)
          VALUES('CUS-FAKE','Fictional Quote Buyer','跟进中','2026-10-01','2026-10-01')""")
        self.conn.execute("""INSERT INTO contacts(
          id,customer_id,email,verify_result,is_do_not_send)
          VALUES('CON-FAKE','CUS-FAKE','buyer@example.invalid','通过',0)""")
        self.conn.execute("""INSERT INTO tasks(
          id,customer_id,task_type,status,kind,action,
          created_at,updated_at)
          VALUES('TSK-FAKE','CUS-FAKE','opportunity_follow_quote_sample',
                 'open','follow_up','Ask for quote feedback',
                 '2026-10-25','2026-10-25')""")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,contact_id,to_addr,subject,body_text,body_html,
          status,approval_status,smtp_message_id,sent_at,created_at,updated_at)
          VALUES('EML-SENT','CUS-FAKE','CON-FAKE','buyer@example.invalid',
            'Offer','Old synthetic quotation from China','',
            'sent','approved','<sent-synthetic@example.invalid>',
            '2026-10-23 14:00:00','2026-10-23','2026-10-23')""")
        m={
            "to_addr":"buyer@example.invalid","cc":None,
            "subject":"Re: Offer","body_text":"Any feedback on the quotation?\n\nBest regards, Alex",
            "body_html":"<p>Any feedback on the quotation?</p>",
            "attachments_json":"[]","send_at_beijing":"2026-10-29 11:00",
            "reply_to_inbound_id":None,"in_reply_to":None,"references_json":"[]",
        }
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,contact_id,task_id,to_addr,cc,subject,body_text,
          body_html,attachments_json,send_at_beijing,reply_to_inbound_id,
          in_reply_to,references_json,content_hash,status,approval_status,
          created_at,updated_at)
          VALUES('EML-DRAFT','CUS-FAKE','CON-FAKE','TSK-FAKE',
                 ?,?,?,?,?,?,?,?,?,?,?,'awaiting_approval',
                 'awaiting_approval','2026-10-28','2026-10-28')""",
          (*[m[k] for k in ("to_addr","cc","subject","body_text","body_html",
           "attachments_json","send_at_beijing","reply_to_inbound_id",
           "in_reply_to","references_json")],EOS.compute_content_hash(m)))
        self.conn.commit()

    def test_quote_followup_uses_real_sent_parent_and_repairs_once(self):
        self.assertTrue(EFS._is_no_reply_followup_task(
            dict(self.conn.execute("SELECT * FROM tasks WHERE id='TSK-FAKE'").fetchone())))
        first=EFS.reconcile_untouched_quote_followup_threads(self.conn)
        self.assertEqual(first["repaired"],1)
        repaired=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        self.assertEqual(repaired["in_reply_to"],"<sent-synthetic@example.invalid>")
        self.assertIn("Original Message",repaired["body_text"])
        self.assertIn("Old synthetic quotation",repaired["body_text"])
        self.assertEqual(repaired["content_hash"],EOS.compute_content_hash(repaired))
        self.assertEqual(repaired["status"],"awaiting_approval")
        self.assertEqual(repaired["approval_status"],"awaiting_approval")
        self.assertIsNone(repaired["sent_at"])
        self.assertEqual(EFS.reconcile_untouched_quote_followup_threads(
            self.conn)["repaired"],0)

    def test_manual_or_approved_draft_never_changes(self):
        for state,field in (("user_changed","updated_at"),("approved","approval_status")):
            with self.subTest(state=state):
                self.conn.execute("UPDATE email_outbox SET "+field+"=? WHERE id='EML-DRAFT'",
                                  ("2026-10-28 01:00" if field=="updated_at"
                                   else "approved",))
                before=dict(self.conn.execute(
                    "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
                self.assertEqual(EFS.reconcile_untouched_quote_followup_threads(
                    self.conn)["repaired"],0)
                after=dict(self.conn.execute(
                    "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
                self.assertEqual(before,after)
                self.conn.execute("UPDATE email_outbox SET "+field+"=? WHERE id='EML-DRAFT'",
                                  ("2026-10-28" if field=="updated_at"
                                   else "awaiting_approval",))

    def test_central_approval_editor_preserves_direct_parent_when_body_edited(self):
        EFS.reconcile_untouched_quote_followup_threads(self.conn)
        self.conn.commit()
        before=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        new_text="Hello Buyer,\n\nPlease share feedback on the previous offer.\n\nBest regards, Alex"
        with patch.object(RE,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            result=RE.update_email_draft(
                "EML-DRAFT",RE.EmailDraftPatch(
                    body_text=new_text,send_at_beijing="2026-11-02 12:00",
                    reason="synthetic human edit"),
            )
        self.assertTrue(result["ok"])
        after=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        self.assertNotEqual(after["content_hash"],before["content_hash"])
        self.assertIn("Please share feedback",after["body_text"])
        self.assertIn("Original Message",after["body_text"])
        self.assertIn("> Old synthetic quotation from China",after["body_text"])
        self.assertIn("<blockquote",after["body_html"])
        self.assertEqual(after["in_reply_to"],"<sent-synthetic@example.invalid>")
        self.assertEqual(json.loads(after["references_json"]),[
            "<sent-synthetic@example.invalid>"])
        self.assertEqual(after["status"],"awaiting_approval")
        self.assertEqual(after["approval_status"],"awaiting_approval")
        self.assertEqual(after["content_hash"],EOS.compute_content_hash(after))
        self.assertIsNone(after["sent_at"])
        parent=EFS._linked_outbound_thread_parent(
            self.conn,dict(self.conn.execute(
                "SELECT * FROM tasks WHERE id='TSK-FAKE'").fetchone()),
            dict(self.conn.execute(
                "SELECT * FROM contacts WHERE id='CON-FAKE'").fetchone()))
        self.assertTrue(ERB.has_matching_parent_quote(
            after["body_text"],after["body_html"],parent))
        RE._ensure_followup_thread_integrity(self.conn,after)
        RE._ensure_visible_reply_quote(self.conn,after)
        payload=EOS.mcp_payload(after)
        self.assertEqual(payload["in_reply_to"],after["in_reply_to"])
        self.assertEqual(payload["references"],json.loads(after["references_json"]))
        self.assertIn("Old synthetic quotation",payload["body"])
        self.assertIn("<blockquote",payload["html"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)

    def test_repeated_body_edits_preserve_identical_old_quote_bytes(self):
        EFS.reconcile_untouched_quote_followup_threads(self.conn)
        # A harmless manual style change to the quoted HTML must survive.
        self.conn.execute(
            """UPDATE email_outbox SET body_html=REPLACE(
                body_html,'margin-top:16px','margin-top:19px')
               WHERE id='EML-DRAFT'""")
        before_update=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        self.conn.execute(
            "UPDATE email_outbox SET content_hash=? WHERE id='EML-DRAFT'",
            (EOS.compute_content_hash(before_update),))
        self.conn.commit()
        before=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        text_quote=before["body_text"].split(
            "------------------ Original Message ------------------",1)[1]
        html_quote=before["body_html"].split(
            '<br><div class="gmail_quote"',1)[1]
        with patch.object(RE,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            for changed in ("Buyer,\n\nChecking the quote.",
                            "Buyer,\n\nAny questions about the COA?",
                            "Buyer,\n\nCould you share the expected order date?"):
                outcome=RE.update_email_draft(
                    "EML-DRAFT",RE.EmailDraftPatch(body_text=changed))
                d=outcome["item"]
                self.assertEqual(d["body_text"].split(
                    "------------------ Original Message ------------------",1)[1],
                    text_quote)
                self.assertEqual(d["body_html"].split(
                    '<br><div class="gmail_quote"',1)[1],html_quote)
                self.assertEqual(d["body_text"].count(
                    "------------------ Original Message ------------------"),1)
                self.assertEqual(d["in_reply_to"],"<sent-synthetic@example.invalid>")
                self.assertEqual(json.loads(d["references_json"]),
                                 ["<sent-synthetic@example.invalid>"])
                self.assertEqual(d["status"],"awaiting_approval")
                self.assertIsNone(d["sent_at"])

    def test_threaded_draft_rejects_task_or_contact_swap_and_html_only_edit(self):
        EFS.reconcile_untouched_quote_followup_threads(self.conn)
        self.conn.commit()
        before=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        for changed in ({"task_id":None,"body_text":"Edited"},
                        {"contact_id":None,"body_text":"Edited"},
                        {"body_html":"<p>New HTML only</p>"}):
            with self.subTest(changed=changed):
                with patch.object(RE,"get_conn",side_effect=lambda:db.get_conn(self.path)):
                    with self.assertRaises(RE.HTTPException) as err:
                        RE.update_email_draft(
                            "EML-DRAFT",RE.EmailDraftPatch(**changed))
                self.assertIn(err.exception.status_code,(400,409))
                self.assertEqual(dict(self.conn.execute(
                    "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone()),
                    before)

    def test_unverifiable_thread_fails_closed_instead_of_dropping_history(self):
        self.conn.execute(
            """UPDATE email_outbox SET task_id=NULL,
                in_reply_to='<sent-synthetic@example.invalid>',
                references_json='["<sent-synthetic@example.invalid>"]'
               WHERE id='EML-DRAFT'""")
        self.conn.commit()
        before=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        with patch.object(RE,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            with self.assertRaises(RE.HTTPException) as exc:
                RE.update_email_draft(
                    "EML-DRAFT",RE.EmailDraftPatch(
                        body_text="Edited text with no traceable original"))
        self.assertEqual(exc.exception.status_code,409)
        self.assertEqual(dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone()),
            before)

    def test_editor_refuses_change_recipient_into_existing_thread(self):
        EFS.reconcile_untouched_quote_followup_threads(self.conn)
        self.conn.commit()
        before=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        with patch.object(RE,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            with self.assertRaises(RE.HTTPException) as ctx:
                RE.update_email_draft(
                    "EML-DRAFT",RE.EmailDraftPatch(
                        body_text="My edited reply",
                        to_addr="different@example.invalid"))
        self.assertEqual(ctx.exception.status_code,409)
        after=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        self.assertEqual(after,before)

    def test_background_repairs_edited_quote_missing_only_visible_parent(self):
        original_text='My hand edited answer.\n\nBest regards, Alex'
        original_html='<p>My hand edited answer.</p>'
        self.conn.execute(
            """UPDATE email_outbox SET
               body_text='My hand edited answer.\n\nBest regards, Alex',
               body_html='<p>My hand edited answer.</p>',
               in_reply_to='<sent-synthetic@example.invalid>',
               references_json='["<sent-synthetic@example.invalid>"]',
               updated_at='2026-10-30 19:41'
               WHERE id='EML-DRAFT'""")
        row=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        self.conn.execute(
            "UPDATE email_outbox SET content_hash=? WHERE id='EML-DRAFT'",
            (EOS.compute_content_hash(row),))
        self.conn.commit()
        r=EFS.reconcile_edited_quote_followup_quotes(self.conn)
        self.assertEqual(r["repaired"],1)
        new=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
        self.assertIn("My hand edited answer",new["body_text"])
        self.assertIn("Original Message",new["body_text"])
        self.assertIn("Old synthetic quotation",new["body_text"])
        self.assertTrue(new["body_text"].startswith(original_text+"\n\n"))
        self.assertTrue(new["body_html"].startswith(original_html))
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["approval_status"],"awaiting_approval")
        self.assertIsNone(new["sent_at"])
        self.assertEqual(new["content_hash"],EOS.compute_content_hash(new))
        self.assertEqual(EFS.reconcile_edited_quote_followup_quotes(
            self.conn)["repaired"],0)

    def test_background_does_not_rewrite_approved_or_wrong_parent(self):
        for change in (
            {"approval_status":"approved"},
            {"in_reply_to":"<unrelated@example.invalid>"},
            {"to_addr":"other@example.invalid"},
        ):
            with self.subTest(change=change):
                self.conn.execute(
                    """UPDATE email_outbox SET
                       body_text='Manually edited answer',
                       body_html='<p>Manually edited answer</p>',
                       in_reply_to='<sent-synthetic@example.invalid>',
                       references_json='["<sent-synthetic@example.invalid>"]',
                       approval_status='awaiting_approval',
                       to_addr='buyer@example.invalid'
                       WHERE id='EML-DRAFT'""")
                self.conn.execute(
                    "UPDATE email_outbox SET "+next(iter(change))+"=? WHERE id='EML-DRAFT'",
                    (next(iter(change.values())),))
                row=dict(self.conn.execute(
                    "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
                self.conn.execute(
                    "UPDATE email_outbox SET content_hash=? WHERE id='EML-DRAFT'",
                    (EOS.compute_content_hash(row),))
                before=dict(self.conn.execute(
                    "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
                self.assertEqual(EFS.reconcile_edited_quote_followup_quotes(
                    self.conn)["repaired"],0)
                after=dict(self.conn.execute(
                    "SELECT * FROM email_outbox WHERE id='EML-DRAFT'").fetchone())
                self.assertEqual(after,before)
