"""M6-88 synthetic identity, customer, signature and draft life-cycle."""
import unittest
import json
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests, IRIS
import sales_auth_context as AUTH
import email_outbox_service as EOS

class IndependentDraftCreationTests(unittest.TestCase):
    def setUp(self):
        fx=OriginalScopedEditTests("test_original_email_signature_tab_is_private_and_revokes_only_own_draft")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.conn=fx.conn
        self.payload={"contact_id":"CON-I","task_id":None,
           "to_addr":"i@example.test","cc":None,
           "subject":"Fictional test source inquiry",
           "body_text":"Hello, we can review a fictional material request.",
           "attachments":[],"send_at_beijing":None}
        self.endpoint="/api/customers/CUS-IRIS/email-outbox"

    def create(self,data=None,uid=IRIS,path=None):
        return self.fx.request("POST",path or self.endpoint,data or self.payload,uid=uid)

    def test_mine_is_created_and_is_visible_to_only_my_review(self):
        r=self.create()
        self.assertEqual(r.status_code,200,r.text)
        item=r.json()
        self.assertTrue(item["ok"])
        self.assertFalse(item["email_sent"])
        self.assertFalse(item["send_available"])
        row=self.fx.row("email_outbox",item["id"])
        self.assertEqual(row["status"],"awaiting_approval")
        self.assertEqual(row["approval_status"],"awaiting_approval")
        self.assertEqual(row["sales_owner_user_id"],IRIS)
        self.assertEqual(row["created_by_user_id"],IRIS)
        self.assertEqual(row["mailbox_account_id"],"mail_iris_mock")
        self.assertEqual(row["sender_identity_hash"],EOS.canonical_content(row)["sender_identity_hash"])
        self.assertEqual(row["content_hash"],EOS.compute_content_hash(row))
        self.assertEqual(EOS.mandatory_ai_source_errors(row,self.conn),[])
        self.assertEqual(self.conn.execute("""SELECT COUNT(*) FROM change_log
            WHERE entity='email_outbox' AND entity_id=? AND field='created'
              AND actor='web' AND changed_at=?""",
            (item["id"],row["created_at"])).fetchone()[0],1)
        self.assertIn("Iris",row["body_text"])
        self.assertNotIn("Alex",row["body_text"])
        path="/api/email-approvals"
        mine=self.fx.client.get(path,headers=AUTH.make_headers("GET",path,b"",IRIS,self.fx.SECRET if hasattr(self.fx,"SECRET") else "m632-fake-auth-signing-key-for-original-form-test-abcdef"))
        self.assertEqual(mine.status_code,200,mine.text)
        self.assertIn(item["id"],[x["id"] for x in mine.json()["items"]])
        self.assertNotIn("EML-ALEX",[x["id"] for x in mine.json()["items"]])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events").fetchone()[0],0)
        self.assertEqual(self.create().status_code,409)

    def test_other_owner_mailbox_and_contact_rejected(self):
        self.assertEqual(self.create(uid="usr_alex").status_code,403)
        self.assertEqual(self.create(path="/api/customers/CUS-ALEX/email-outbox").status_code,403)
        self.assertEqual(self.create({**self.payload,"to_addr":"other@example.test"}).status_code,409)
        self.assertEqual(self.create({**self.payload,"contact_id":"CON-A"}).status_code,409)
        self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-I'")
        self.conn.commit()
        self.assertEqual(self.create().status_code,409)

    def test_missing_signature_and_nonmanual_task_rejected(self):
        self.conn.execute("DELETE FROM email_account_signatures WHERE account_id='mail_iris_mock'")
        self.conn.commit()
        self.assertEqual(self.create().status_code,409)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox WHERE created_by_user_id=?",(IRIS,)).fetchone()[0],0)
        self.conn.execute("""INSERT INTO email_account_signatures(
           account_id,signature_text,signature_html,show_logo,version)
           VALUES('mail_iris_mock','Best regards,\\nIris',
           '<div>Best regards,<br>Iris</div>',0,1)""")
        self.conn.commit()
        r=self.create({**self.payload,"task_id":"TSK-SEND"})
        self.assertEqual(r.status_code,409,r.text)

    def test_draft_only_and_followup_thread_stays_empty(self):
        created=self.create()
        self.assertEqual(created.status_code,200,created.text)
        row=self.fx.row("email_outbox",created.json()["id"])
        self.assertIsNone(row["reply_to_inbound_id"])
        self.assertIsNone(row["in_reply_to"])
        self.assertEqual(json.loads(row["references_json"]),[])
        self.assertIsNone(row["approved_content_hash"])
        self.assertIsNone(row["crm_event_id"])
        self.assertIsNone(row["sent_at"])
