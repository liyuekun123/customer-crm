"""M6-29: mailboxes, not customer ownership, decide communication visibility."""
from __future__ import annotations
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import db
import sales_auth_context as AUTH
import multi_sales_live_readonly_app as LIVE
import multi_sales_company_shared_read as COMPANY
import multi_sales_original_tools_read as TOOLS

SIGN_KEY="m629-separate-fake-employees-1234567890abcdef1234567890"
IRIS="usr_fake_iris"
ALEX="usr_alex"


class StrictMailPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m629-private-email-")
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"fake_crm.db"
        self.conn=sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        self.conn.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES(?,'iris@lanjingchemical.com','Iris Fake','sales','active')",(IRIS,))
        # db.init_db already seeds Alex's independent legacy email account.
        self.conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_iris_fake','LANJING','email','iris@lanjingchemical.com','verified',1)""")
        self.conn.execute("INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active) VALUES(?,'mail_iris_fake','owner',1,1)",(IRIS,))
        # Same customer remains Alex-owned to prove email privacy is never
        # based on current customer owner or company-wide read permission.
        self.conn.execute("INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-FAKE','Fictional Buyer','usr_alex')")
        for id,channel,direction in (("EVT-ALEX","email","in"),
                                     ("EVT-IRIS","email","in"),
                                     ("EVT-BIZ","other","out"),
                                     ("EVT-UNLINKED","email","in")):
            self.conn.execute("""INSERT INTO events(id,customer_id,channel,direction,
                subject,summary,body) VALUES(?,'CUS-FAKE',?,?,?,?,'private fake body')""",
                (id,channel,direction,id,"Fake summary "+id))
        for id,eid,aid,uid in (("INB-ALEX","EVT-ALEX",None,"1"),
                               ("INB-IRIS","EVT-IRIS","mail_iris_fake","2")):
            self.conn.execute("""INSERT INTO email_inbound(
                id,imap_folder,imap_uidvalidity,imap_uid,references_json,to_json,cc_json,
                body_truncated,attachments_json,kind,match_status,customer_id,event_id,
                mailbox_account_id) VALUES(?,'INBOX','123',?,'[]','[]','[]',0,'[]',
                'reply','matched','CUS-FAKE',?,?)""",(id,uid,eid,aid))
        for eid,aid in (("EML-ALEX",None),("EML-IRIS","mail_iris_fake")):
            self.conn.execute("""INSERT INTO email_outbox(id,customer_id,
                references_json,attachments_json,status,approval_status,
                needs_attention,bounced_recipients_json,recipient_results_json,
                ai_metadata_json,subject,mailbox_account_id)
                VALUES(?,'CUS-FAKE','[]','[]','awaiting_approval',
                'awaiting_approval',1,'[]','[]','{}',?,?)""",
                (eid,"Private "+eid,aid))
        self.conn.commit()
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1",
            "CRM_EMPLOYEE_SCOPED_WRITES_ENABLED":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.app=LIVE.create_app(identity_db=self.path,company_db=self.path,
                                 auth_secret=SIGN_KEY,test_only=True)
        self.client=TestClient(self.app)
        self.addCleanup(self.client.close)

    def req(self,uid,path):
        headers=AUTH.make_headers("GET",path,b"",uid,SIGN_KEY)
        return self.client.get(path,headers=headers)

    def test_iris_does_not_see_alex_replies_even_for_shared_customer(self):
        iris=self.req(IRIS,"/api/employee-workspace/tools/replies").json()
        self.assertEqual([x["id"] for x in iris["items"]],["EVT-IRIS"])
        self.assertEqual(iris["scope"],"current_employee_mailbox_only")
        alex=self.req(ALEX,"/api/employee-workspace/tools/replies").json()
        self.assertEqual([x["id"] for x in alex["items"]],["EVT-ALEX"])
        # An unlinked email event cannot be exposed by customer ownership.
        self.assertNotIn("EVT-UNLINKED",[x["id"] for x in iris["items"]])

    def test_original_m636_email_status_and_attention_are_mailbox_private(self):
        for uid,own,foreign in ((IRIS,"INB-IRIS","INB-ALEX"),
                                (ALEX,"INB-ALEX","INB-IRIS")):
            data=self.req(uid,"/api/email-replies/status").json()
            ids={x["id"] for x in data["recent"]}
            self.assertIn(own,ids)
            self.assertNotIn(foreign,ids)
        iris=self.req(IRIS,"/api/attention-center").json()
        self.assertIn("EML-IRIS",str(iris["items"]))
        self.assertNotIn("EML-ALEX",str(iris["items"]))
        alex=self.req(ALEX,"/api/attention-center").json()
        self.assertIn("EML-ALEX",str(alex["items"]))
        self.assertNotIn("EML-IRIS",str(alex["items"]))
        self.assertEqual(self.req(IRIS,"/api/ui-pulse").json()["approvals"]["count"],1)
        self.assertEqual(self.req(ALEX,"/api/ui-pulse").json()["approvals"]["count"],1)
        # URLs cannot override the signed mailbox source or switch to Alex.
        switched=self.req(IRIS,"/api/email-replies/status?scope=company&owner=usr_alex")
        self.assertEqual({x["id"] for x in switched.json()["recent"]},{"INB-IRIS"})

    def test_original_m636_shared_event_dossier_never_shows_alex_email_attachment(self):
        self.conn.execute("UPDATE events SET attachments='[\"alex-private.pdf\"]' WHERE id='EVT-ALEX'")
        self.conn.execute("UPDATE events SET attachments='[\"iris-private.pdf\"]' WHERE id='EVT-IRIS'")
        self.conn.execute("UPDATE events SET attachments='[\"common-business.pdf\"]' WHERE id='EVT-BIZ'")
        self.conn.commit()
        iris=self.req(IRIS,"/api/dossier").json()
        titles={r["file"] for r in iris["items"]}
        self.assertIn("iris-private.pdf",titles)
        self.assertIn("common-business.pdf",titles)
        self.assertNotIn("alex-private.pdf",titles)

    def test_m637_p1_history_requires_actual_personal_outbox_evidence(self):
        # The same shared customer and manually assigned task cannot grant
        # ownership of another employee's email/P1 retry history.
        for task_id,outbox in (("TSK-P1-ALEX","EML-ALEX"),
                               ("TSK-P1-IRIS","EML-IRIS")):
            note="【系统高风险异常待处理】\n异常键：email:"+outbox+"\n风险类型：send_result_unconfirmed"
            self.conn.execute("""INSERT INTO tasks(id,customer_id,action,status,note)
                VALUES(?,'CUS-FAKE','Synthetic P1 email risk','open',?)""",
                (task_id,note))
        self.conn.commit()
        iris=self.req(IRIS,"/api/p1-history?source_kind=email").json()
        self.assertEqual([r["id"] for r in iris["items"]],["TSK-P1-IRIS"])
        self.assertNotIn("EML-ALEX",str(iris))
        alex=self.req(ALEX,"/api/p1-history?source_kind=email").json()
        self.assertEqual([r["id"] for r in alex["items"]],["TSK-P1-ALEX"])
        self.assertNotIn("EML-IRIS",str(alex))

    def test_no_switch_to_company_email_by_query_parameters(self):
        path="/api/employee-workspace/tools/replies?owner=usr_alex&scope=company&account=mail_alex_fake"
        iris=self.req(IRIS,path)
        self.assertEqual(iris.status_code,200)
        self.assertEqual([x["id"] for x in iris.json()["items"]],["EVT-IRIS"])
        for key in ("bounces","ai-replies","p1-history","followups","email-signature"):
            row=self.req(IRIS,"/api/employee-workspace/tools/"+key).json()
            self.assertEqual(row.get("scope"),"current_employee_mailbox_only")
            self.assertNotIn("EML-ALEX",str(row["items"]))

    def test_original_alex_approval_api_has_strict_iris_mailbox_provenance(self):
        iris=self.req(IRIS,"/api/email-approvals?sent_history_limit=20")
        self.assertEqual(iris.status_code,200,iris.text[:300])
        self.assertEqual({r["id"] for r in iris.json()["items"]},{"EML-IRIS"})
        self.assertNotIn("EML-ALEX",str(iris.json()))
        self.assertFalse(iris.json()["send_enabled"])
        alex=self.req(ALEX,"/api/email-approvals")
        self.assertEqual(alex.status_code,200,alex.text[:300])
        self.assertIn("EML-ALEX",str(alex.json()))
        self.assertNotIn("EML-IRIS",str(alex.json()))
        unrelated=self.req(IRIS,"/api/whatsapp-approvals").json()
        self.assertEqual(unrelated["items"],[])
        self.assertFalse(unrelated["channel_ready"])

    def test_m638_shared_customer_private_outbox_and_detail_are_separate(self):
        for uid,own,foreign in ((IRIS,"EML-IRIS","EML-ALEX"),
                                (ALEX,"EML-ALEX","EML-IRIS")):
            path="/api/customers/CUS-FAKE/email-outbox?active_only=1"
            rows=self.req(uid,path)
            self.assertEqual(rows.status_code,200,rows.text)
            self.assertEqual({x["id"] for x in rows.json()["items"]},{own})
            self.assertNotIn(foreign,rows.text)
            details=self.req(uid,"/api/customers/CUS-FAKE")
            self.assertEqual(details.status_code,200)
            self.assertEqual(details.json()["customer"]["name"],"Fictional Buyer")
        self.assertFalse(self.req(IRIS,"/api/customers/CUS-FAKE").json()
                         ["customer"]["employee_policy"]["can_edit_customer"])

    def test_personal_notifications_read_receipts_never_expose_alex(self):
        for nid,outbox,cid in (("N-ALEX","EML-ALEX","CUS-FAKE"),
                               ("N-IRIS","EML-IRIS","CUS-FAKE"),
                               ("N-ORPHAN",None,"CUS-FAKE")):
            self.conn.execute("""INSERT INTO crm_notifications(
              id,kind,title,body,dedupe_key,customer_id,outbox_id)
              VALUES(?,'approved_unscheduled',?,?,?, ?,?)""",
              (nid,"Notification "+nid,"Private text "+nid,nid,cid,outbox))
        self.conn.commit()
        mine=self.req(IRIS,"/api/notifications?limit=150").json()
        self.assertEqual([x["id"] for x in mine["items"]],["N-IRIS"])
        self.assertNotIn("N-ALEX",str(mine))
        self.assertNotIn("N-ORPHAN",str(mine))
        other=self.req(ALEX,"/api/notifications").json()
        self.assertEqual([x["id"] for x in other["items"]],["N-ALEX"])
        self.assertEqual(self.req(IRIS,"/api/notifications?owner=usr_alex").json()["counts"]["total"],1)
        import json
        def post_as(uid,path):
            body=b"{}"
            headers=AUTH.make_headers("POST",path,body,uid,SIGN_KEY)
            return self.client.post(path,content=body,headers={**headers,"Content-Type":"application/json"})
        denied=post_as(IRIS,"/api/notifications/N-ALEX/read")
        self.assertEqual(denied.status_code,403)
        done=post_as(IRIS,"/api/notifications/read-all")
        self.assertEqual(done.status_code,200,done.text)
        self.assertEqual(done.json()["marked"],1)
        receipts=self.conn.execute("SELECT notification_id,user_id FROM crm_notification_user_receipts").fetchall()
        self.assertEqual([tuple(r) for r in receipts],[("N-IRIS",IRIS)])
        self.assertEqual(self.req(IRIS,"/api/notifications").json()["counts"]["unread"],0)
        self.assertEqual(self.req(ALEX,"/api/notifications").json()["counts"]["unread"],1)

    def test_original_menus_and_shared_customer_business_information_remain(self):
        iris=self.req(IRIS,"/api/employee-workspace/customers").json()
        self.assertEqual(iris["total"],1)
        detail=self.req(IRIS,"/api/employee-workspace/customers/CUS-FAKE/detail").json()
        self.assertEqual(detail["customer"]["owner_user_id"],ALEX)
        self.assertEqual({r["id"] for r in detail["relations"]["events"]},{"EVT-IRIS","EVT-BIZ"})
        self.assertEqual([r["id"] for r in detail["relations"]["outbox"]],["EML-IRIS"])
        self.assertNotIn("EVT-ALEX",str(detail["relations"]))
        history=self.req(IRIS,"/api/employee-workspace/events").json()
        self.assertEqual({x["id"] for x in history["items"]},{"EVT-IRIS","EVT-BIZ"})
        inbox=self.req(IRIS,"/api/employee-workspace/outbox").json()
        self.assertEqual([r["id"] for r in inbox["items"]],["EML-IRIS"])
        self.assertEqual(self.req(IRIS,"/api/employee-workspace/summary").json()["counts"]["events"],2)
        self.assertEqual(self.req(IRIS,"/api/employee-workspace/tools/quotes").status_code,200)

    def test_unauthenticated_and_omitted_actor_fail_closed(self):
        self.assertEqual(self.client.get("/api/employee-workspace/tools/replies").status_code,401)
        self.assertEqual(TOOLS.read(self.conn,"replies")["items"],[])
        self.assertEqual(TOOLS.read(self.conn,"p1-history")["total"],0)
        self.assertEqual(TOOLS.read(self.conn,"email-signature")["total"],0)


if __name__=="__main__":unittest.main()
