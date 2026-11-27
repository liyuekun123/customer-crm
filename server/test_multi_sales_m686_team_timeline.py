"""M6-86 real company-linked email timeline shared; draft controls remain private."""
from __future__ import annotations
import unittest
from test_multi_sales_original_ui_contract import OriginalUIContractTests

class SharedTeamTimelineTests(unittest.TestCase):
    def setUp(self):
        fixture=OriginalUIContractTests("test_canonical_alex_html_and_javascript_bytes_not_copied")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.conn=fixture.conn
        self.get=fixture.get
        self.conn.execute("""INSERT INTO channel_accounts(id,company_id,channel,
            address_normalized,verification_status,enabled)
            VALUES('mail_fake_iris','LANJING','email','iris@lanjingchemical.com','verified',0)""")
        self.conn.execute("""INSERT INTO user_channel_bindings(user_id,account_id,
            permission,is_default,active)
            VALUES('usr_fake_iris','mail_fake_iris','owner',1,1)""")
        for eid,cid,direction,title,body,source,typ in [
            ("EVT-ALEX-OUT","CUS-FAKE","out","Supply AO","Alex confirms available","Email MCP 自动回写","首轮开发"),
            ("EVT-IRIS-OUT","CUS-FAKE","out","UV offer","Iris sent quote","Email MCP 自动回写","首轮开发"),
            ("EVT-IN","CUS-FAKE","in","Re: Supply AO","Client asks for COA","Email MCP IMAP回复同步","客户回复"),
            ("EVT-BOUNCE","CUS-FAKE","in","Undeliverable","Delivery failure notice","Email MCP IMAP退信同步","退信"),
            ("EVT-FOREIGN","CUS-IRIS","out","Other customer","Unrelated subject","Email MCP 自动回写","首轮开发"),
            ("EVT-DRAFT","CUS-FAKE","out","Unsent draft","Never share unsent draft","manual","准备"),
            ("EVT-FAKE","CUS-FAKE","out","Unproven event","Never share unsupported event","manual","首轮开发")
        ]:
            self.conn.execute("""INSERT INTO events(
                id,customer_id,channel,direction,subject,body,summary,source,
                event_type,occurred_at_bj) VALUES(?,?,'email',?,?,?,?,?,?, '2026-10-29 09:00:00')""",
                (eid,cid,direction,title,body,"",source,typ))
        for mid,cid,eid,account,owner,status,subject,body in [
            ("EML-A","CUS-FAKE","EVT-ALEX-OUT",None,"usr_alex","sent","Supply AO","Alex confirms available"),
            ("EML-I","CUS-FAKE","EVT-IRIS-OUT","mail_fake_iris","usr_fake_iris","sent","UV offer","Iris sent quote"),
            ("EML-OTHER","CUS-IRIS","EVT-FOREIGN",None,"usr_alex","sent","Other customer","Unrelated subject"),
            ("EML-DRAFT","CUS-FAKE","EVT-DRAFT",None,"usr_alex","awaiting_approval","Unsent draft","Never share unsent draft")
        ]:
            self.conn.execute("""INSERT INTO email_outbox(
                id,customer_id,crm_event_id,mailbox_account_id,sales_owner_user_id,
                status,sent_at,subject,body_text,to_addr,cc)
                VALUES(?,?,?,?,?,?, '2026-10-29 09:00:00',?,?, 'buyer@example.invalid','manager@example.invalid')""",
                (mid,cid,eid,account,owner,status,subject,body))
        for eid,owner,account in [
            ("EVT-ALEX-OUT","usr_alex",None),
            ("EVT-IRIS-OUT","usr_fake_iris","mail_fake_iris"),
            ("EVT-IN","usr_alex",None),
            ("EVT-BOUNCE","usr_alex",None),
            ("EVT-FOREIGN","usr_alex",None)
        ]:
            self.conn.execute("""UPDATE activity_attribution
                SET sales_owner_user_id=?,channel_account_id=?,
                    attribution_method='owner_at_event_creation'
                WHERE event_id=?""",(owner,account,eid))
        self.conn.commit()

    def test_two_employees_both_see_real_emails_and_replies(self):
        result=self.get("/api/customers/CUS-FAKE/timeline")
        self.assertEqual(result.status_code,200,result.text)
        data=result.json()
        messages={e["id"]:e for e in data["events"]}
        for name in ("EVT-ALEX-OUT","EVT-IRIS-OUT","EVT-IN","EVT-BOUNCE"):
            self.assertIn(name,messages)
            self.assertTrue(messages[name]["shared_email_readonly"])
        self.assertEqual(messages["EVT-ALEX-OUT"]["subject"],"Supply AO")
        self.assertEqual(messages["EVT-ALEX-OUT"]["body"],"Alex confirms available")
        self.assertEqual(messages["EVT-ALEX-OUT"]["sales_owner_name"],"Alex Li")
        self.assertEqual(messages["EVT-IRIS-OUT"]["body"],"Iris sent quote")
        self.assertEqual(messages["EVT-IRIS-OUT"]["sales_owner_name"],"Fake Iris")
        self.assertEqual(messages["EVT-IRIS-OUT"]["mail_from"],"iris@lanjingchemical.com")
        self.assertEqual(messages["EVT-IN"]["body"],"Client asks for COA")
        self.assertEqual(messages["EVT-ALEX-OUT"]["mail_to"],"buyer@example.invalid")
        self.assertEqual(messages["EVT-ALEX-OUT"]["mail_cc"],"manager@example.invalid")
        self.assertEqual(data["shared_email_count"],4)

    def test_drafts_unsupported_events_and_other_customer_not_shared(self):
        first=self.get("/api/customers/CUS-FAKE/timeline").text
        for secret in ("Never share unsent draft","Never share unsupported event","Unrelated subject"):
            self.assertNotIn(secret,first)
        second=self.get("/api/customers/CUS-IRIS/timeline").json()
        self.assertEqual(second["shared_email_count"],1)
        self.assertEqual(second["events"][0]["body"],"Unrelated subject")
        self.assertNotIn("Client asks for COA",str(second))

    def test_status_reversal_removes_already_shared_message(self):
        self.conn.execute("UPDATE email_outbox SET status='failed' WHERE id='EML-A'")
        self.conn.commit()
        result=self.get("/api/customers/CUS-FAKE/timeline").json()
        self.assertEqual(result["shared_email_count"],3)
        self.assertNotIn("Alex confirms available",str(result))

    def test_approval_and_private_outbox_still_owner_only(self):
        mail=self.get("/api/customers/CUS-FAKE/email-outbox?active_only=0")
        self.assertEqual(mail.status_code,200)
        self.assertNotIn("EML-A",mail.text)
        self.assertNotIn("Alex confirms available",mail.text)
        self.assertIn("EML-I",mail.text)
        approvals=self.get("/api/email-outbox")
        self.assertNotIn("Never share unsent draft",approvals.text)
        self.assertNotIn("EML-DRAFT",approvals.text)

    def test_incorrect_or_unmatched_inbound_never_shared(self):
        self.conn.execute("""INSERT INTO events(id,customer_id,channel,direction,
            subject,body,source,event_type) VALUES('EVT-UNLINKED','CUS-FAKE',
            'email','in','Untrusted','UNTRUSTED_BODY','unknown_import','客户回复')""")
        self.conn.commit()
        result=self.get("/api/customers/CUS-FAKE/timeline")
        self.assertEqual(result.status_code,200)
        self.assertNotIn("UNTRUSTED_BODY",result.text)
