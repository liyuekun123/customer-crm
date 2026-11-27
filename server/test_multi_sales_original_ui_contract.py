"""M6-30: SAME original Alex frontend, employee-scoped backend API adapters.

All tests use a temporary fictional CRM; no production customer or SMTP call.
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch

from fastapi.testclient import TestClient

import db
import queries as CUSTOMER_QUERIES
import multi_sales_live_readonly_app as LIVE
import sales_auth_context as AUTH
import multi_sales_original_customer_page as ORIGINAL
import customer_intake as INTAKE
import multi_sales_original_tools_m636 as ORIGINAL_TOOLS
import email_engagement_service as ENGAGEMENT
import router_email_engagement as ENGAGEMENT_API


SIGNING_KEY="m630-canonical-front-end-contract-0123456789abcdefghijkl"


class OriginalUIContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m630_same_frontend_")
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"fictional.sqlite"
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        self.conn.execute("""INSERT INTO crm_users(
            id,username,display_name,role,status)
            VALUES('usr_fake_iris','iris@lanjingchemical.com','Fake Iris','sales','active')""")
        self.conn.execute("""INSERT INTO customers(id,name,owner_user_id,
             country,priority,status) VALUES
             ('CUS-FAKE','Synthetic Company', 'usr_alex','Fictionland','A','准备')""")
        self.conn.execute("""INSERT INTO customers(id,name,owner_user_id,
             country,priority,status) VALUES
             ('CUS-IRIS','Synthetic Iris Customer','usr_fake_iris','Testland','B','准备')""")
        self.conn.execute("""INSERT INTO events(id,customer_id,channel,direction,
             subject,body) VALUES('EVT-FAKE-ALEX','CUS-FAKE','email','in',
             'Old private email','Do not show')""")
        self.conn.commit()
        self.env=patch.dict(os.environ,{
            "CRM_TEST_MODE":"1","CRM_EMPLOYEE_SCOPED_WRITES_ENABLED":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.app=LIVE.create_app(identity_db=self.path,company_db=self.path,
                                 auth_secret=SIGNING_KEY,test_only=True,
                                 website_monitor_runtime=lambda:{
                                    "enabled":True,"thread_alive":True,
                                    "interval_seconds":120})
        self.client=TestClient(self.app)
        self.addCleanup(self.client.close)

    def get(self,path,uid="usr_fake_iris"):
        headers=AUTH.make_headers("GET",path,b"",uid,SIGNING_KEY)
        return self.client.get(path,headers=headers)

    def test_company_agent_execution_log_requires_signed_admin(self):
        import multi_sales_native_asgi_m640 as NATIVE
        from datetime import datetime
        from zoneinfo import ZoneInfo
        bj=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        path="/api/agent-execution-log?date="+bj
        self.assertEqual(self.client.get(path).status_code,401)
        self.assertEqual(self.get(path).status_code,403)
        approved=self.get(path,uid="usr_alex")
        self.assertEqual(approved.status_code,200,approved.text)
        self.assertEqual(approved.json()["scope"],"all_company_agent_runs_admin_only")
        self.assertEqual(self.get("/api/agent-execution-log/orchestrator/NOPE",
                                  uid="usr_alex").status_code,404)
        self.assertEqual(self.get("/api/agent-execution-log/orchestrator/NOPE").status_code,403)
        person={"id":"usr_alex","username":"alexli","role":"admin","status":"active"}
        self.assertEqual(NATIVE._admin_personal_route(str(self.path),person,
            {"path":"/api/agent-execution-log","method":"GET"}),"scoped")
        self.assertEqual(NATIVE._admin_personal_route(str(self.path),person,
            {"path":"/api/agent-execution-log/orchestrator/ORC-TEST","method":"GET"}),"scoped")

    def test_signed_tracking_switch_posts_reach_scoped_routers(self):
        """The pilot middleware must not 405 the two explicitly reviewed writes."""
        ENGAGEMENT.migrate_empty_schema(self.conn)
        self.conn.commit()
        def connection():
            conn=sqlite3.connect(self.path)
            conn.row_factory=sqlite3.Row
            return conn
        def send(path, enabled, uid="usr_alex"):
            body=('{"enabled":'+('true' if enabled else 'false')+'}').encode()
            headers=AUTH.make_headers("POST",path,body,uid,SIGNING_KEY)
            headers["Content-Type"]="application/json"
            return self.client.post(path,content=body,headers=headers)
        global_path="/api/employee-workspace/engagement/v1/switches"
        customer_path=("/api/employee-workspace/engagement/v1/"
                       "customers/CUS-FAKE/switch")
        with (patch.dict(os.environ,{
                  "CRM_EMAIL_ENGAGEMENT_MODE":"owner_test",
                  "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1"}),
              patch.object(ENGAGEMENT_API,"get_conn",side_effect=connection),
              patch.object(ENGAGEMENT_API,"_ro",side_effect=connection)):
            self.assertEqual(self.client.post(global_path,json={"enabled":True}).status_code,401)
            self.assertEqual(send(global_path,True,"usr_fake_iris").status_code,403)
            on=send(global_path,True)
            self.assertEqual(on.status_code,200,on.text)
            self.assertEqual(on.json()["tracking_mode"],"live")
            customer_off=send(customer_path,False)
            self.assertEqual(customer_off.status_code,200,customer_off.text)
            self.assertFalse(customer_off.json()["effective_enabled"])
            self.assertEqual(send(customer_path,True,"usr_fake_iris").status_code,404)
            off=send(global_path,False)
            self.assertEqual(off.status_code,200,off.text)
            self.assertEqual(off.json()["tracking_mode"],"off")
            self.assertEqual(send("/api/employee-workspace/engagement/v1/unknown",True).status_code,405)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_customer_keyword_search_supports_full_and_partial_cus_id(self):
        self.conn.execute("""INSERT INTO customers(
            id,name,aliases,domain,owner_user_id,country,priority,status)
            VALUES('CUS-0441','Fictional Polymer Buyer','Fictional Alias',
                   'fictional-polymer.example','usr_fake_iris','Fictionland','B','准备')""")
        self.conn.commit()

        for query in ('CUS-0441','cus-0441','0441'):
            with self.subTest(query=query):
                old_api=CUSTOMER_QUERIES.fetch_customers(
                    self.conn,q=query,excluded='all')
                self.assertEqual([c['id'] for c in old_api['items']],['CUS-0441'])
                for uid in ('usr_alex','usr_fake_iris'):
                    response=self.get('/api/customers?q='+quote(query),uid=uid)
                    self.assertEqual(response.status_code,200,response.text[:200])
                    self.assertEqual([c['id'] for c in response.json()['items']],
                                     ['CUS-0441'])

        for query in ('Fictional Polymer','Fictional Alias','fictional-polymer.example'):
            with self.subTest(previous_search=query):
                old_api=CUSTOMER_QUERIES.fetch_customers(
                    self.conn,q=query,excluded='all')
                self.assertIn('CUS-0441',[c['id'] for c in old_api['items']])
                response=self.get('/api/customers?q='+quote(query))
                self.assertIn('CUS-0441',[c['id'] for c in response.json()['items']])

        html=(ORIGINAL.WEB/'index.html').read_text('utf-8')
        shared=(ORIGINAL.WEB/'employee_original_customers.js').read_text('utf-8')
        self.assertIn('搜索客户编号 / 公司',html)
        self.assertIn('[x.id,x.name,x.domain,x.country,x.owner_name]',shared)
        self.assertIn('搜索 CUS 编号',shared)

    def test_canonical_alex_html_and_javascript_bytes_not_copied(self):
        page=self.get("/original-crm-preview?view=customers")
        self.assertEqual(page.status_code,200,page.text[:200])
        self.assertEqual(page.text,(ORIGINAL.WEB/"index.html").read_text("utf-8"))
        default=self.get("/")
        self.assertEqual(default.status_code,200,default.text[:200])
        self.assertEqual(default.content,page.content)
        self.assertEqual(self.client.get("/").status_code,401)
        # Previous workbench stays available as a signed rollback path.
        fallback=self.get("/employee-workspace")
        self.assertEqual(fallback.status_code,200)
        self.assertNotEqual(fallback.content,default.content)
        for route,filename in (("/app.js","app.js"),
                               ("/styles.css","styles.css"),
                               ("/admin_mailbox_m677.js","admin_mailbox_m677.js"),
                               ("/knowledge.js","knowledge.js"),
                               ("/customer_intake_guide.js","customer_intake_guide.js")):
            response=self.get(route)
            self.assertEqual(response.status_code,200,route)
            self.assertEqual(response.content,(ORIGINAL.WEB/filename).read_bytes())

    def test_m718_today_website_status_same_card_but_owner_scoped_and_no_sync(self):
        # Website monitoring is company infrastructure, not a license to
        # display another sales employee's inquiry/attachment/AI response.
        self.conn.execute("""INSERT INTO website_inquiry_sync_state(
          scope,last_remote_id,bootstrap_completed,last_sync_at)
          VALUES('website_inquiry:lanjingchemical.com',7,1,
                 '2026-11-04 15:30:00')""")
        secret='f'*32+'.pdf'
        self.conn.executemany("""INSERT INTO website_inbound(
           id,remote_message_id,company,customer_id,status,content,
           remote_created_at)
           VALUES(?,?,?,?,?,?,?)""",[
             ('WEB-FAKE-IRIS',7,'Fictional Iris Inquiry','CUS-IRIS','applied',
              'Website Attachment: Iris TDS.pdf (99 bytes)\n'
              'Website Attachment Token: '+secret,'2026-11-04 15:30:00'),
             ('WEB-FAKE-ALEX',6,'ADMIN-PRIVATE-INQUIRY','CUS-FAKE','needs_review',
              'Private admin sample request','2026-11-04 15:20:00'),
        ])
        self.conn.commit()
        path='/api/website-inquiries/status'
        status=self.get(path)
        self.assertEqual(status.status_code,200,status.text)
        payload=status.json()
        self.assertEqual(payload['website_domain'],'lanjingchemical.com')
        self.assertTrue(payload['enabled'])
        self.assertTrue(payload['thread_alive'])
        self.assertEqual(payload['state']['last_sync_at'],'2026-11-04 15:30:00')
        self.assertFalse(payload['can_trigger_sync'])
        self.assertEqual(payload['scope'],'employee_owned_website_inquiries')
        self.assertEqual(payload['counts'].get('applied'),1)
        self.assertEqual(payload['counts'].get('needs_review',0),0)
        self.assertEqual(len(payload['recent']),1)
        self.assertEqual(payload['recent'][0]['customer_id'],'CUS-IRIS')
        self.assertEqual(payload['recent'][0]['attachment_name'],'Iris TDS.pdf')
        self.assertTrue(payload['recent'][0]['has_attachment'])
        self.assertNotIn(secret,status.text)
        self.assertNotIn('ADMIN-PRIVATE-INQUIRY',status.text)
        alex=self.get(path,uid='usr_alex')
        self.assertEqual(alex.json()['counts'].get('needs_review'),1)
        self.assertNotIn('Fictional Iris Inquiry',alex.text)
        self.assertEqual(self.client.get(path).status_code,401)
        # Employees can refresh a read-only card. They cannot trigger the
        # company-wide website-sync process through this employee adapter.
        self.assertEqual(self.client.post(path.replace('/status','/sync'),
            headers=AUTH.make_headers('POST','/api/website-inquiries/sync',
                                      b'','usr_fake_iris',SIGNING_KEY)).status_code,405)

    def test_m718_sales_today_keeps_inquiry_monitor_in_tools_only(self):
        page=self.get('/').text
        script=self.get('/app.js').text
        runtime=self.get('/api/runtime-control').json()
        self.assertFalse(runtime['can_toggle_runtime'])
        self.assertTrue(runtime['workspace']['safe_mode'])
        self.assertNotIn('id="websiteInquiryMonitor"',page)
        self.assertIn('id="todayBody"',page)
        self.assertIn('data-tool="website-inquiries"',page)
        self.assertIn('"website-inquiries": loadToolWebsiteInquiries',script)
        self.assertIn('id="websiteInquiryMonitor"',script)
        self.assertIn('data-today-target="todayReplyCard"',script)
        self.assertIn('const maySync = status.can_trigger_sync !== false;',script)
        self.assertIn('btn.disabled = state.can_toggle_runtime === false;',script)
        self.assertNotIn('澜晶自动化待启用',script)
        self.assertIn('const anchor = $("#toolsBody");',script)
        self.assertNotIn('insertBefore(host, anchor);',script)
        self.assertIn('我的 AI 开发信 · 账号准备状态',script)

    def test_m719_iris_agent_log_shows_company_failures_without_alex_customer_details(self):
        # Company shared runtime health is not private mailbox content or an
        # owner-specific achievement. It must appear in both employees' UI.
        self.conn.execute("""INSERT INTO worker_orchestrator_runs(
            id,mode,status,requested_limit,requested_by,started_at,
            finished_at,completed_steps,stopped_after,error,
            result_json,created_at,updated_at)
            VALUES('ORC-FAKE-ERROR','execute','failed',5,
                   'orchestrator_background',datetime('now','localtime'),
                   datetime('now','localtime'),0,'inbound_sync',
                   'SENSITIVE_ALEX_ONLY_NAME_2026','{}',
                   datetime('now','localtime'),datetime('now','localtime'))""")
        self.conn.commit()
        # Today's clock may differ from machine local clock in CI.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        bj=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        self.conn.execute("""UPDATE worker_orchestrator_runs
            SET started_at=?,finished_at=? WHERE id='ORC-FAKE-ERROR'""",
            (bj+' 09:00:00',bj+' 09:00:00'))
        self.conn.commit()
        payload=self.get('/api/agent-daily-activity?limit=30').json()
        self.assertEqual(payload["scope"],
                         "employee_changes_and_shared_company_orchestrator")
        self.assertEqual(payload["recent_runs"][0]["id"],"ORC-FAKE-ERROR")
        self.assertEqual(payload["recent_runs"][0]["status"],"failed")
        self.assertEqual(payload["recent_runs"][0]["stopped_after"],"inbound_sync")
        self.assertEqual(payload["recent_runs"][0]["effective_actions"],0)
        self.assertEqual(payload["recent_runs"][0]["scope"],
                         "company_background_health_only")
        self.assertEqual(payload["counts"]["failed_runs"],1)
        self.assertEqual(payload["counts"]["actions"],0)
        self.assertNotIn("SENSITIVE_ALEX_ONLY_NAME_2026",str(payload))
        self.assertIn('agentDay.scope === "employee_changes_and_shared_company_orchestrator"',
                      self.get('/app.js').text)

    def test_shared_crm_page_has_no_employee_only_inherited_signature_csp(self):
        # Same frontend rendering rules for admin and sales; email content
        # itself still runs in script-disabled sandboxed iframe.
        for path in ("/","/employee-workspace","/original-crm-preview"):
            result=self.get(path)
            self.assertEqual(result.status_code,200,path)
            self.assertNotIn("content-security-policy",result.headers,path)
            self.assertEqual(result.headers.get("x-frame-options"),"DENY")
        # A media/API response does NOT inherit relaxed page behavior.
        api=self.get("/api/session/me")
        self.assertEqual(api.status_code,200)
        self.assertIn("default-src 'none'",api.headers["content-security-policy"])
        logo=self.get("/signature-logo.png")
        self.assertEqual(logo.status_code,200)
        self.assertEqual(logo.headers["content-type"],"image/png")
        self.assertEqual(logo.content[:8],b"\x89PNG\r\n\x1a\n")
        self.assertEqual(logo.content,(ORIGINAL.WEB/"signature-logo.png").read_bytes())

    def test_employee_tools_do_not_stick_at_loading_and_old_staging_banner_is_gone(self):
        html=self.get("/").text
        js=self.get("/app.js").text
        self.assertNotIn("澜晶 · 安全筹备阶段",html)
        self.assertNotIn("邮件/WA 实际发送与自动开发待验收后启用",html)
        self.assertNotIn('id="crmArchiveNotice"',html)
        self.assertIn('id="toolsBody"',html)
        self.assertIn("Promise.resolve().then(loader).catch",js)
        self.assertIn('id="retryToolLoad"',js)
        self.assertIn("toolRenderVersion",js)
        self.assertIn('typeof loadToolEmployeeMailboxes === "function"',js)
        self.assertIn("邮件签名",html)
        self.assertIn("邮箱地址检查",html)

    def test_intake_progress_uses_same_full_owner_scoped_projection_for_both_accounts(self):
        # Both owners use the canonical API-backed intake + shared Worker
        # tables. No real domains, IMAP or research provider are accessed.
        import json
        created={}
        for uid,tag in (("usr_fake_iris","IRIS"),("usr_alex","ALEX")):
            values=INTAKE.cleaned(INTAKE.Lead(
                company_name="Fictional "+tag+" Additives Buyer",
                website="https://"+tag.lower()+".test.example",
                country="Fictionland",
                notes="Synthetic "+tag+" intake; no outbound authorization",
                products=["AO-168"]))
            result=INTAKE.submit(self.conn,values,owner=uid,
                                 source="external_agent",direct=True)
            self.assertEqual(result["status"],"created_hold")
            created[tag]=(result["submission_id"],result["customer_id"])
            sid,cid=created[tag]
            self.conn.execute("""INSERT INTO crm_intake_research_jobs(
                id,intake_id,customer_id,status,attempts,due_at,last_error,
                created_at,updated_at)
                VALUES(?,?,?,'needs_human',3,'2026-11-02 12:00:00',?,
                       '2026-11-02 09:00:00','2026-11-02 12:00:00')""",
                ("IRJ-"+tag,sid,cid,"unverified_"+tag+"_official_site"))
            self.conn.execute("""INSERT INTO crm_intake_trial_jobs(
                customer_id,stage,attempts,last_error,next_attempt_at,updated_at)
                VALUES(?,'needs_human',1,?,
                       '2026-11-02 12:00:00','2026-11-02 12:00:00')""",
                (cid,"company_category_not_established_"+tag))
        self.conn.commit()
        iris=self.get("/api/intake/overview").json()
        alex=self.get("/api/intake/overview",uid="usr_alex").json()
        for report,tag,other,uid in (
            (iris,"IRIS","ALEX","usr_fake_iris"),
            (alex,"ALEX","IRIS","usr_alex"),
        ):
            self.assertEqual(report["counts"]["created_hold"],1)
            self.assertEqual(report["research_counts"]["needs_human"],1)
            self.assertEqual(report["trial_counts"]["needs_human"],1)
            self.assertEqual(len(report["submissions"]),1)
            lead=report["submissions"][0]
            self.assertEqual(lead["id"],created[tag][0])
            self.assertEqual(lead["research_status"],"needs_human")
            self.assertEqual(lead["research_attempts"],3)
            self.assertIn("unverified_"+tag,lead["research_error"])
            self.assertTrue(lead["progress"])
            self.assertEqual(lead["progress"]["trial_stage"],"needs_human")
            self.assertTrue(lead["progress"]["next_action_owner"])
            self.assertFalse(lead["progress"]["trial_ready_for_review"])
            self.assertNotIn("unverified_"+other,json.dumps(report))
            canonical=INTAKE.overview_for_owner(self.conn,uid)
            self.assertEqual(report["submissions"],canonical["submissions"])
            self.assertEqual(report["research_counts"],canonical["research_counts"])
            self.assertEqual(report["trial_counts"],canonical["trial_counts"])
            self.assertEqual(report["scope"],"own_staff_intake_requests_only")
        self.assertIn("trialCounts.awaiting_approval",self.get("/app.js").text)
        self.assertIn("next_action_owner",self.get("/app.js").text)

    def test_intake_transfer_does_not_reveal_new_owner_private_mail_funnel(self):
        self.conn.execute("""INSERT INTO crm_integration_tokens(
            id,owner_user_id,label,token_hash,permission,created_at,expires_at)
            VALUES('TOK-FAKE-IRIS','usr_fake_iris','Synthetic Agent',
                   'faketokenhashiris0123456789','direct',
                   '2026-11-02 09:00:00','2099-12-31 09:00:00')""")
        values=INTAKE.cleaned(INTAKE.Lead(
            company_name="Transferred Fictional Packaging",
            website="https://transfer.test.example",country="Fictionland"))
        added=INTAKE.submit(self.conn,values,owner="usr_fake_iris",
                            source="external_agent",token_id="TOK-FAKE-IRIS",
                            direct=True)
        cid=added["customer_id"]
        # Ownership transfer does not transfer private mailbox identity.
        self.conn.execute("UPDATE customers SET owner_user_id='usr_alex' WHERE id=?",(cid,))
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,
            references_json,attachments_json,status,approval_status,subject,
            mailbox_account_id,sales_owner_user_id)
            VALUES(?,?,'[]','[]','sent','approved',
                   'Alex-only synthetic history',NULL,'usr_alex')""",
            ("EML-TRANSFER-ALEX",cid))
        self.conn.execute("""INSERT INTO email_inbound(
            id,customer_id,imap_folder,imap_uidvalidity,imap_uid,
            references_json,to_json,cc_json,attachments_json,
            body_truncated,kind,match_status,mailbox_account_id)
            VALUES(?,?,'INBOX','100','33','[]','[]','[]','[]',
                   0,'reply','matched',NULL)""",
            ("INB-TRANSFER-ALEX",cid))
        self.conn.commit()
        iris=self.get("/api/intake/overview").json()
        self.assertEqual(len(iris["submissions"]),1)
        self.assertIsNone(iris["submissions"][0]["progress"])
        self.assertEqual(iris["research_counts"],{})
        self.assertEqual(iris["trial_counts"],{})
        funnel=iris["tokens"][0]["funnel"]
        self.assertEqual(funnel["created"],1)
        for key in ("accounts_with_drafts","accounts_with_sends","accounts_with_replies"):
            self.assertEqual(funnel[key],0,key)
        self.assertNotIn("Alex-only synthetic history",str(iris))
        self.assertNotIn("EML-TRANSFER-ALEX",str(iris))

    def test_original_customer_and_business_contracts_remain_shared(self):
        customers=self.get("/api/customers?q=Synthetic%20Company&limit=500&compact=1")
        self.assertEqual(customers.status_code,200,customers.text[:300])
        self.assertEqual(customers.json()["total"],1)
        item=customers.json()["items"][0]
        self.assertEqual(item["owner_user_id"],"usr_alex")
        self.assertEqual(item["n_inbound_real"],0)
        self.assertEqual(self.get("/api/customers/CUS-FAKE").json()["customer"]["name"],
                         "Synthetic Company")
        timeline=self.get("/api/customers/CUS-FAKE/timeline")
        self.assertEqual(timeline.status_code,200)
        self.assertEqual(timeline.json()["events"],[])
        self.assertEqual(self.get("/api/stats").json()["inbound"],0)
        self.assertEqual(self.get("/api/quotes").status_code,200)
        self.assertEqual(self.get("/api/products").status_code,200)
        self.assertIn("statuses",self.get("/api/taxonomy").json())

    def test_employee_customer_list_shows_only_own_real_due_tasks(self):
        import datetime
        today=datetime.date.today().isoformat()
        past=(datetime.date.today()-datetime.timedelta(days=3)).isoformat()
        future=(datetime.date.today()+datetime.timedelta(days=7)).isoformat()
        for tid,cid,assignee,due in (
            ("TSK-OWN-DUE","CUS-IRIS","usr_fake_iris",past),
            ("TSK-OWN-LATER","CUS-IRIS","usr_fake_iris",future),
            ("TSK-ALEX-PRIVATE","CUS-FAKE","usr_alex",past),
        ):
            self.conn.execute("""INSERT INTO tasks(
                id,customer_id,action,status,due_date,assigned_user_id,
                worker_state,is_send) VALUES(?,?,'Synthetic reminder','open',?,?,'manual_only',0)""",
                (tid,cid,due,assignee))
        self.conn.commit()
        listed=self.get("/api/customers?limit=100").json()["items"]
        by_id={item["id"]:item for item in listed}
        self.assertEqual(by_id["CUS-IRIS"]["next_due"],past)
        self.assertTrue(by_id["CUS-IRIS"]["need_followup"])
        self.assertIsNone(by_id["CUS-FAKE"]["next_due"])
        self.assertFalse(by_id["CUS-FAKE"]["need_followup"])
        # An employee can see the shared company/customer, but never the
        # other employee's private due-task date or reminder flag.
        listed_alex=self.get("/api/customers?limit=100",uid="usr_alex").json()["items"]
        alex={item["id"]:item for item in listed_alex}
        self.assertEqual(alex["CUS-FAKE"]["next_due"],past)
        self.assertTrue(alex["CUS-FAKE"]["need_followup"])
        self.assertIsNone(alex["CUS-IRIS"]["next_due"])

    def test_employee_stats_unread_matches_personal_notification_panel(self):
        self.conn.execute("""INSERT INTO crm_notifications(
            id,kind,title,customer_id,dedupe_key,occurrence_count,last_occurred_at)
            VALUES('NTF-OWN','business_task','Fake own task','CUS-IRIS',
                   'synthetic:own-task',1,'2026-11-03 09:00:00')""")
        self.conn.execute("""INSERT INTO crm_notifications(
            id,kind,title,customer_id,dedupe_key,occurrence_count,last_occurred_at)
            VALUES('NTF-FOREIGN','business_task','Fake other task','CUS-FAKE',
                   'synthetic:other-task',1,'2026-11-03 09:00:00')""")
        self.conn.commit()
        stats=self.get("/api/stats").json()
        notices=self.get("/api/notifications").json()
        self.assertEqual(stats["notifications_unread"],1)
        self.assertEqual(notices["counts"]["unread"],1)
        self.assertEqual([r["id"] for r in notices["items"]],["NTF-OWN"])
        self.assertEqual(self.get("/api/stats",uid="usr_alex").json()["notifications_unread"],1)

    def test_notifications_read_all_is_complete_and_never_crosses_owners(self):
        # The UI is paged at 150 and the original read-all implementation
        # silently stopped at 300. A real user pressing '全部已读' should
        # clear every authorized unread item, not leave a stuck red badge.
        rows=[(f"NTF-SYN-{i:04d}","business_task",
               "Synthetic task notice","CUS-IRIS",f"fake-notice:{i:04d}",
               1,"2026-11-03 09:00:00") for i in range(325)]
        rows.append(("NTF-SYN-FOREIGN","business_task","Other owner notice",
                     "CUS-FAKE","fake-notice:foreign",1,"2026-11-03 09:00:00"))
        self.conn.executemany("""INSERT INTO crm_notifications(
            id,kind,title,customer_id,dedupe_key,occurrence_count,
            last_occurred_at) VALUES(?,?,?,?,?,?,?)""",rows)
        self.conn.commit()
        notice=self.get("/api/notifications?limit=150").json()
        self.assertEqual(len(notice["items"]),150)
        self.assertEqual(notice["counts"]["unread"],325)
        self.assertEqual(self.get("/api/stats").json()["notifications_unread"],325)
        self.assertEqual(self.get("/api/notifications",uid="usr_alex")
                         .json()["counts"]["unread"],1)
        # Oldest item remains addressable despite being outside the API
        # listing LIMIT. Mark it before bulk-read; bulk should mark 324.
        self.assertEqual(self.send("/api/notifications/NTF-SYN-0000/read",{})
                         .json()["marked"],1)
        bulk=self.send("/api/notifications/read-all",{})
        self.assertEqual(bulk.status_code,200,bulk.text)
        self.assertEqual(bulk.json()["marked"],324)
        self.assertEqual(self.get("/api/notifications").json()
                         ["counts"]["unread"],0)
        self.assertEqual(self.get("/api/stats").json()["notifications_unread"],0)
        self.assertEqual(self.send("/api/notifications/read-all",{})
                         .json()["marked"],0)
        self.assertEqual(self.get("/api/notifications",uid="usr_alex")
                         .json()["counts"]["unread"],1)
        forbidden=self.send("/api/notifications/NTF-SYN-FOREIGN/read",{})
        self.assertEqual(forbidden.status_code,403,forbidden.text)
        # A fresh occurrence of a previously read message becomes unread
        # again. The receipt is per user and per occurrence count.
        self.conn.execute("""UPDATE crm_notifications
            SET occurrence_count=occurrence_count+1
            WHERE id='NTF-SYN-0000'""")
        self.conn.commit()
        self.assertEqual(self.get("/api/notifications").json()
                         ["counts"]["unread"],1)
        self.assertEqual(self.send("/api/notifications/NTF-SYN-0000/read",{})
                         .json()["marked"],1)
        self.assertEqual(self.get("/api/notifications").json()
                         ["counts"]["unread"],0)

    def test_third_sales_account_has_same_due_and_notification_isolation(self):
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
            VALUES('usr_third','morgan@lanjingchemical.com','Fake Morgan','sales','active')""")
        self.conn.execute("""INSERT INTO customers(
            id,name,owner_user_id,country,priority,status,excluded)
            VALUES('CUS-THIRD','Synthetic Third Customer','usr_third',
                   'Fictionland','B','待开发',0)""")
        self.conn.execute("""INSERT INTO customers(
            id,name,owner_user_id,country,priority,status,excluded)
            VALUES('CUS-THIRD-HOLD','Synthetic Third Held','usr_third',
                   'Fictionland','C','待背调',1)""")
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,action,status,due_date,assigned_user_id,
            worker_state,is_send) VALUES
            ('TSK-THIRD','CUS-THIRD','Third fake action','open',
             '2020-01-01','usr_third','manual_only',0),
            ('TSK-THIRD-HOLD','CUS-THIRD-HOLD','Held fake action','open',
             '2020-01-01','usr_third','manual_only',0)""")
        self.conn.execute("""INSERT INTO crm_notifications(
            id,kind,title,customer_id,dedupe_key,occurrence_count,last_occurred_at)
            VALUES('NTF-THIRD','business_task','Third fake task','CUS-THIRD',
                   'synthetic:third-task',1,'2026-11-03 09:00:00')""")
        self.conn.commit()
        third_rows=self.get("/api/customers?limit=100",uid="usr_third").json()["items"]
        third={r["id"]:r for r in third_rows}
        self.assertEqual(third["CUS-THIRD"]["next_due"],"2020-01-01")
        self.assertTrue(third["CUS-THIRD"]["need_followup"])
        self.assertIsNone(third["CUS-THIRD-HOLD"]["next_due"])
        self.assertFalse(third["CUS-THIRD-HOLD"]["need_followup"])
        self.assertIsNone(third["CUS-IRIS"]["next_due"])
        self.assertIsNone(third["CUS-FAKE"]["next_due"])
        self.assertEqual(
            self.get("/api/stats",uid="usr_third").json()["notifications_unread"],1)
        self.assertEqual(
            self.get("/api/stats",uid="usr_fake_iris").json()["notifications_unread"],0)
        self.assertEqual(
            self.get("/api/stats",uid="usr_alex").json()["notifications_unread"],0)

    def test_iris_original_today_uses_real_owner_jobs_not_empty_placeholder(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        today=now[:10]
        for cid,name,owner in (("CUS-IRIS-2","Synthetic Iris Two","usr_fake_iris"),
                                ("CUS-IRIS-3","Synthetic Iris Three","usr_fake_iris")):
            self.conn.execute("""INSERT INTO customers(
                id,name,owner_user_id,status,excluded)
                VALUES(?,?,?,'待开发',0)""",(cid,name,owner))
        samples=(
            ("INT-IRIS-DONE","CUS-IRIS","usr_fake_iris","done"),
            ("INT-IRIS-RETRY","CUS-IRIS-2","usr_fake_iris","retry"),
            ("INT-IRIS-HELD","CUS-IRIS-3","usr_fake_iris","needs_human"),
            ("INT-ALEX-HELD","CUS-FAKE","usr_alex","needs_human"),
        )
        for intake_id,cid,owner,status in samples:
            self.conn.execute("""INSERT INTO crm_customer_intake(
                id,owner_user_id,source,request_key,name,status,
                customer_id,created_at,updated_at)
                VALUES(?,?,'external_agent',?,'Fictional Polymer','created_hold',
                       ?,?,?)""",(intake_id,owner,intake_id,cid,now,now))
            self.conn.execute("""INSERT INTO crm_intake_research_jobs(
                id,intake_id,customer_id,status,due_at,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?)""",
                ("JOB-"+intake_id,intake_id,cid,status,now,now,now))
        self.conn.execute("""INSERT INTO tasks(id,customer_id,action,status,
            assigned_user_id,is_send,worker_state,due_date)
            VALUES('TASK-IRIS-TODAY','CUS-IRIS','Synthetic plan',
                   'open','usr_fake_iris',0,'manual_only',?)""",(today,))
        self.conn.execute("""INSERT INTO worker_orchestrator_runs(
            id,mode,status,requested_by,started_at,finished_at,
            result_json,created_at,updated_at)
            VALUES('RUN-BACKGROUND-FAKE','execute','completed',
                   'orchestrator_background',?,?, '{}',?,?)""",
            (now,now,now,now))
        self.conn.commit()
        with patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING",
                                      "CRM_ORCHESTRATOR_ENABLED":"1",
                                      "CRM_TASK_WORK_ORCHESTRATOR_MODE":"safe_write"}):
            work=self.get("/api/workbench?compact=1").json()
            queue=self.get("/api/agent-work/queue?limit=12&compact=1").json()
            activity=self.get("/api/agent-daily-activity?limit=30").json()
            runtime=self.get("/api/runtime-control").json()
            alex_queue=self.get("/api/agent-work/queue?limit=12",uid="usr_alex").json()
        self.assertEqual(work["counts"]["overdue"],0)
        self.assertEqual(work["counts"]["planned_today"],1)
        self.assertEqual(work["counts"]["today_work_plan_total"],1)
        self.assertEqual([x["customer_id"] for x in work["planned_today"]],
                         ["CUS-IRIS"])
        self.assertEqual(work["owner_intake_progress"]["total"],3)
        self.assertEqual(work["owner_intake_progress"]["done"],1)
        self.assertEqual(work["owner_intake_progress"]["needs_evidence"],1)
        self.assertEqual(work["counts"]["worker_research_backlog"],1)
        self.assertEqual(work["counts"]["worker_research_due_now"],1)
        self.assertEqual(work["counts"]["today_work_plan_auto"],1)
        self.assertEqual(queue["counts"]["auto"],1)
        self.assertEqual(queue["counts"]["human"],0)
        self.assertEqual(queue["counts"]["evidence_hold"],1)
        self.assertFalse(queue["can_trigger_run"])
        self.assertTrue(queue["automation"]["enabled"])
        self.assertEqual(queue["automation"]["status"],"company_shared_background")
        self.assertNotIn("CUS-FAKE",str(queue))
        self.assertTrue(runtime["automation_enabled"])
        self.assertTrue(runtime["employee_worker_activated"])
        self.assertFalse(runtime["whatsapp_send_enabled"])
        self.assertTrue(any("CUS-IRIS"==x["customer_id"]
                            for x in activity["items"]))
        self.assertNotIn("CUS-FAKE",str(activity))
        self.assertEqual(alex_queue["owner_intake_progress"]["total"],1)
        self.assertEqual(alex_queue["counts"]["human"],0)
        self.assertEqual(alex_queue["counts"]["evidence_hold"],1)
        self.assertNotIn("CUS-IRIS",str(alex_queue))

    def test_today_seven_day_window_and_distinct_actionable_customers(self):
        from datetime import datetime,timedelta
        from zoneinfo import ZoneInfo
        current=datetime.now(ZoneInfo("Asia/Shanghai")).date()
        # Two overdue tasks belong to the SAME customer; the headline says
        # 'actionable customers' and therefore must not count it twice.
        samples=(
            ("OVER1","CUS-IRIS","usr_fake_iris",-2),
            ("OVER2","CUS-IRIS","usr_fake_iris",-1),
            ("TODAY","CUS-IRIS","usr_fake_iris",0),
            ("TOMORROW","CUS-IRIS","usr_fake_iris",1),
            ("DAY7","CUS-IRIS","usr_fake_iris",7),
            ("DAY8","CUS-IRIS","usr_fake_iris",8),
            ("DAY60","CUS-IRIS","usr_fake_iris",60),
            ("ALEXOVER","CUS-FAKE","usr_alex",-1),
        )
        for tid,cid,owner,days in samples:
            self.conn.execute("""INSERT INTO tasks(id,customer_id,action,status,
                  assigned_user_id,is_send,worker_state,due_date)
                  VALUES(?,?,?,'open',?,0,'manual_only',?)""",
                  ("TASK-"+tid,cid,"Synthetic future "+tid,owner,
                   (current+timedelta(days=days)).isoformat()))
        self.conn.commit()
        report=self.get("/api/workbench?compact=1").json()
        self.assertEqual({t["id"] for t in report["overdue"]},
                         {"TASK-OVER1","TASK-OVER2"})
        self.assertEqual({t["id"] for t in report["due_today"]},{"TASK-TODAY"})
        self.assertEqual({t["id"] for t in report["soon"]},
                         {"TASK-TOMORROW","TASK-DAY7"})
        self.assertEqual(report["counts"]["soon"],2)
        self.assertEqual(report["counts"]["planned_soon"],2)
        self.assertEqual(report["counts"]["today_work_plan_total"],3)
        self.assertEqual(report["counts"]["actionable_customers"],1)
        self.assertNotIn("TASK-DAY8",str(report))
        self.assertNotIn("TASK-DAY60",str(report))
        self.assertNotIn("TASK-ALEXOVER",str(report))
        overview=self.get("/api/task-work/overview?limit=8").json()
        self.assertEqual(overview["counts"]["human"],3)
        self.assertEqual({r["id"] for r in overview["human"]},
                         {"TASK-OVER1","TASK-OVER2","TASK-TODAY"})
        other=self.get("/api/workbench?compact=1",uid="usr_alex").json()
        self.assertEqual([r["id"] for r in other["overdue"]],["TASK-ALEXOVER"])
        self.assertEqual(other["counts"]["soon"],0)

    def test_today_private_pending_approval_and_delivery_alerts_not_zero(self):
        for aid,uid,email in (
            ("mail_fake_sales","usr_fake_iris","iris@lanjingchemical.com"),
            ("mail_fake_admin","usr_alex","synthetic-admin@example.test")):
            self.conn.execute("""INSERT INTO channel_accounts(
                id,company_id,channel,address_normalized,
                verification_status,enabled)
                VALUES(?,'LANJING','email',?,'verified',1)""",(aid,email))
            self.conn.execute("""INSERT INTO user_channel_bindings(
                user_id,account_id,permission,is_default,active)
                VALUES(?,?,'owner',1,1)""",(uid,aid))
        for eid,aid,status,approval,attention in (
            ("EML-OWN-APP","mail_fake_sales","awaiting_approval","awaiting_approval",0),
            ("EML-OWN-ERR","mail_fake_sales","delivery_unconfirmed","approved",1),
            ("EML-OTHER-APP","mail_fake_admin","awaiting_approval","awaiting_approval",0),
            ("EML-OTHER-ERR","mail_fake_admin","delivery_unconfirmed","approved",1),
        ):
            self.conn.execute("""INSERT INTO email_outbox(
                id,customer_id,mailbox_account_id,status,approval_status,
                needs_attention,references_json,attachments_json)
                VALUES(?, 'CUS-IRIS',?,?,?,?, '[]','[]')""",
                (eid,aid,status,approval,attention))
        self.conn.commit()
        task=self.get("/api/task-work/overview?limit=8").json()
        queue=self.get("/api/agent-work/queue?limit=12").json()
        self.assertEqual(task["counts"]["approval"],1)
        self.assertEqual(queue["counts"]["approval"],1)
        self.assertEqual(queue["counts"]["attention"],1)
        alex_task=self.get("/api/task-work/overview?limit=8",uid="usr_alex").json()
        alex_queue=self.get("/api/agent-work/queue?limit=12",uid="usr_alex").json()
        self.assertEqual(alex_task["counts"]["approval"],1)
        self.assertEqual(alex_queue["counts"]["approval"],1)
        self.assertEqual(alex_queue["counts"]["attention"],1)

    def test_reply_workbench_requires_applied_personal_mailbox_not_customer_owner(self):
        # A customer is shared; that never makes another employee's private
        # inbound mail available as a reply-review action or its subject.
        for aid,uid,address in (
            ("MAIL-REPLY-SALES","usr_fake_iris","fake-sales@example.test"),
            ("MAIL-REPLY-ADMIN","usr_alex","fake-admin@example.test")):
            self.conn.execute("""INSERT INTO channel_accounts(
                id,company_id,channel,address_normalized,
                verification_status,enabled)
                VALUES(?,'LANJING','email',?,'verified',1)""",(aid,address))
            self.conn.execute("""INSERT INTO user_channel_bindings(
                user_id,account_id,permission,active,is_default)
                VALUES(?,?,'owner',1,1)""",(uid,aid))
        cases=(
            # marker, mailbox, customer owner, match status, task status
            ("OWN","MAIL-REPLY-SALES","CUS-IRIS","applied","open"),
            ("UNMATCHED","MAIL-REPLY-SALES","CUS-IRIS","unmatched","open"),
            ("FOREIGN","MAIL-REPLY-ADMIN","CUS-IRIS","applied","open"),
            ("HANDLED","MAIL-REPLY-SALES","CUS-IRIS","applied","done"),
            ("ALEX","MAIL-REPLY-ADMIN","CUS-FAKE","applied","open"),
        )
        for label,aid,cid,match,status in cases:
            eid="EVT-REPLY-"+label
            self.conn.execute("""INSERT INTO events(
                id,customer_id,channel,direction,event_type,
                occurred_at_bj,body)
                VALUES(?,?,'email','in','客户回复',
                       '2026-11-03 14:00:00',?)""",
                (eid,cid,"Fictional private "+label))
            self.conn.execute("""INSERT INTO email_inbound(
                id,event_id,customer_id,mailbox_account_id,kind,match_status,
                imap_folder,imap_uidvalidity,imap_uid,references_json,
                to_json,cc_json,attachments_json,body_truncated)
                VALUES(?,?,?,?,'reply',?,'INBOX','1',?,'[]','[]','[]','[]',0)""",
                ("INB-"+label,eid,cid,aid,match,label))
            self.conn.execute("""INSERT INTO tasks(
                id,customer_id,event_id,kind,task_type,note,action,status,
                worker_state,is_send,assigned_user_id,due_date)
                VALUES(?,?,?,'action','reply_review',
                   '【客户新回复待处理】 已核验','Handle synthetic reply',?,
                    'pending',0,NULL,'2026-11-03 15:00:00')""",
                ("TSK-REPLY-"+label,cid,eid,status))
        self.conn.execute("""INSERT INTO events(id,customer_id,channel,
            direction,event_type,occurred_at_bj)
            VALUES('EVT-REPLY-WEB','CUS-IRIS','web_form','in','询价',
                   '2026-11-03 15:00:00')""")
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,event_id,kind,task_type,note,action,status,
            worker_state,is_send,due_date)
            VALUES('TSK-REPLY-WEB','CUS-IRIS','EVT-REPLY-WEB','action',
              'reply_review','【客户新回复待处理】 合法官网询盘',
              'Review synthetic inquiry','open','pending',0,
              '2026-11-03 15:00:00')""")
        self.conn.execute("""INSERT INTO events(id,customer_id,channel,
            direction,event_type,occurred_at_bj)
            VALUES('EVT-REPLY-WA','CUS-IRIS','whatsapp','in','客户回复',
                   '2026-11-03 15:00:00')""")
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,event_id,kind,task_type,note,action,status,
            worker_state,is_send,due_date)
            VALUES('TSK-REPLY-WA','CUS-IRIS','EVT-REPLY-WA','action',
              'reply_review','【客户新回复待处理】 未接入的 WhatsApp',
              'Review unverified WA','open','pending',0,
              '2026-11-03 15:00:00')""")
        self.conn.commit()
        sales=self.get("/api/workbench").json()
        self.assertEqual({r["id"] for r in sales["reply_pending"]},
                         {"TSK-REPLY-OWN","TSK-REPLY-WEB"})
        self.assertEqual(sales["counts"]["reply_pending"],2)
        self.assertEqual(sales["counts"]["actionable_customers"],1)
        self.assertFalse(sales["overdue"])
        self.assertEqual(self.get("/api/task-work/overview").json()
                         ["counts"]["human"],0)
        self.assertNotIn("Fictional private FOREIGN",str(sales))
        self.assertNotIn("TSK-REPLY-UNMATCHED",str(sales))
        self.assertNotIn("TSK-REPLY-WA",str(sales))
        admin=self.get("/api/workbench",uid="usr_alex").json()
        self.assertEqual({r["id"] for r in admin["reply_pending"]},
                         {"TSK-REPLY-ALEX"})
        self.assertNotIn("TSK-REPLY-OWN",str(admin))
        listed={r["id"]:r for r in self.get("/api/customers").json()["items"]}
        self.assertTrue(listed["CUS-IRIS"]["need_followup"])
        self.assertIsNotNone(listed["CUS-IRIS"]["next_due"])
        other_listed={r["id"]:r for r in
                      self.get("/api/customers",uid="usr_alex").json()["items"]}
        self.assertIsNone(other_listed["CUS-IRIS"]["next_due"])

    def test_approval_waiting_followups_and_technical_research_are_not_manual_overdue(self):
        from datetime import datetime,timedelta
        from zoneinfo import ZoneInfo
        past=(datetime.now(ZoneInfo("Asia/Shanghai")).date()-
              timedelta(days=5)).isoformat()
        cases=(
            ("APPROVAL","waiting","first_touch","awaiting_email_approval"),
            ("FOLLOWUP","follow_up","no_reply_followup","awaiting_followup"),
            ("RESEARCH","action","lanjing_existing_contact_replacement",
             "research_paused_no_new_evidence"),
            ("COOLDOWN","action","lanjing_existing_contact_replacement",
             "contact_verify_cooldown"),
            ("HUMAN","action","first_touch","needs_human"),
        )
        for label,kind,task_type,state in cases:
            self.conn.execute("""INSERT INTO tasks(id,customer_id,action,
                status,kind,task_type,processing_state,worker_state,is_send,
                due_date,assigned_user_id)
                VALUES(?,'CUS-IRIS',?,'open',?,?,?,NULL,0,?,
                       'usr_fake_iris')""",
                ("TASK-STATE-"+label,"Synthetic "+label,kind,task_type,state,past))
        self.conn.commit()
        work=self.get("/api/workbench").json()
        self.assertEqual([r["id"] for r in work["overdue"]],
                         ["TASK-STATE-HUMAN"])
        self.assertEqual(work["counts"]["overdue"],1)
        self.assertEqual(work["counts"]["reply_pending"],0)
        task=self.get("/api/task-work/overview").json()
        self.assertEqual(task["counts"]["human"],1)
        self.conn.execute("""INSERT INTO customers(
            id,name,owner_user_id,status,excluded)
            VALUES('CUS-WAIT-ONLY','Synthetic approval waiting',
                   'usr_fake_iris','待开发',0)""")
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,action,status,kind,task_type,processing_state,
            worker_state,is_send,due_date,assigned_user_id)
            VALUES('TASK-WAIT-ONLY','CUS-WAIT-ONLY','Synthetic waiting approval',
                   'open','waiting','first_touch','awaiting_email_approval',
                   NULL,0,?,'usr_fake_iris')""",(past,))
        self.conn.commit()
        listed={r["id"]:r for r in self.get("/api/customers").json()["items"]}
        self.assertFalse(listed["CUS-WAIT-ONLY"]["need_followup"])
        self.assertIsNone(listed["CUS-WAIT-ONLY"]["next_due"])

    def test_reply_review_modal_scoped_read_and_human_next_task_without_send(self):
        import json
        self.conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('MAIL-CASE-OWN','LANJING','email',
                   'synthetic-sales@example.test','verified',1)""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,active,is_default)
            VALUES('usr_fake_iris','MAIL-CASE-OWN','owner',1,1)""")
        for label in ("NEXT","NOACTION"):
            eid="EVT-ACT-"+label
            self.conn.execute("""INSERT INTO events(
                 id,customer_id,channel,direction,event_type,
                 subject,body,occurred_at_bj)
                 VALUES(?,'CUS-IRIS','email','in','客户回复',
                        ?,?,'2026-11-03 12:00:00')""",
                 (eid,"Synthetic subject "+label,"Synthetic body "+label))
            self.conn.execute("""INSERT INTO email_inbound(
                id,event_id,customer_id,mailbox_account_id,kind,match_status,
                imap_folder,imap_uidvalidity,imap_uid,references_json,
                to_json,cc_json,attachments_json,body_truncated)
                VALUES(?,?,'CUS-IRIS','MAIL-CASE-OWN','reply','applied',
                    'INBOX','1',?,'[]','[]','[]','[]',0)""",
                ("INB-ACT-"+label,eid,label))
            self.conn.execute("""INSERT INTO tasks(
                id,customer_id,event_id,kind,task_type,note,action,status,
                worker_state,is_send,assigned_user_id)
                VALUES(?,'CUS-IRIS',?,'action','reply_review',
                       '【客户新回复待处理】 合成测试','处理客户新回复','open',
                       'pending',0,'usr_fake_iris')""",
                ("TASK-ACT-"+label,eid))
        self.conn.execute("""INSERT INTO events(id,customer_id,channel,
            direction,event_type,subject,body,occurred_at_bj)
            VALUES('EVT-OTHER-PRIVATE','CUS-IRIS','email','in','客户回复',
                   'Secret foreign email','Do not expose in recent events',
                   '2026-11-03 13:00:00')""")
        self.conn.commit()
        detail=self.get("/api/reply-review/tasks/TASK-ACT-NEXT")
        self.assertEqual(detail.status_code,200,detail.text)
        view=detail.json()
        self.assertEqual(view["email_inbound"]["id"],"INB-ACT-NEXT")
        self.assertEqual(view["reply_event"]["subject"],"Synthetic subject NEXT")
        self.assertFalse(view["capabilities"]["can_generate_email_draft"])
        self.assertFalse(view["capabilities"]["can_generate_whatsapp_suggestion"])
        self.assertNotIn("Secret foreign email",detail.text)
        self.assertNotIn("Do not expose in recent events",detail.text)
        self.assertEqual(self.get("/api/reply-review/tasks/TASK-ACT-NEXT",
                         uid="usr_alex").status_code,403)
        denied=self.send("/api/reply-review/tasks/TASK-ACT-NEXT/no-reply-needed",
                         {},uid="usr_alex")
        self.assertEqual(denied.status_code,403,denied.text)
        self.assertEqual(self.conn.execute("""SELECT status FROM tasks
            WHERE id='TASK-ACT-NEXT'""").fetchone()[0],"open")
        # The same original modal uses human branching actions. A signed
        # employee next-task request must not create or dispatch any mail.
        route="/api/reply-review/tasks/TASK-ACT-NEXT/next-task"
        next_reply=self.send(route,{"action":"Request synthetic TDS",
                                   "kind":"action",
                                   "note":"Synthetic human follow-through"})
        self.assertEqual(next_reply.status_code,200,next_reply.text)
        self.assertFalse(next_reply.json()["email_sent"])
        followup_id=next_reply.json()["next_task_id"]
        saved=dict(self.conn.execute("SELECT * FROM tasks WHERE id=?",
                                    (followup_id,)).fetchone())
        self.assertEqual(saved["worker_state"],"manual_only")
        self.assertEqual(saved["assigned_user_id"],"usr_fake_iris")
        self.assertEqual(saved["is_send"],0)
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?",
                                     ("TASK-ACT-NEXT",)).fetchone()[0],"done")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox"
                                     ).fetchone()[0],0)
        replay=self.send(route,{"action":"Request synthetic TDS","kind":"action"})
        self.assertIn(replay.status_code,(403,409))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM tasks WHERE action='Request synthetic TDS'"
            ).fetchone()[0],1)
        done=self.send("/api/reply-review/tasks/TASK-ACT-NOACTION/no-reply-needed",{})
        self.assertEqual(done.status_code,200,done.text)
        self.assertEqual(done.json()["status"],"done")
        self.assertEqual(self.get("/api/workbench").json()["counts"]
                         ["reply_pending"],0)

    def test_personal_ai_reply_button_uses_signed_shared_route_and_fails_closed(self):
        import multi_sales_original_reply_review_m702 as PERSONAL
        self.conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('MAIL-AI-OWN','LANJING','email',
                   'synthetic-iris@example.test','verified',1)""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,is_default,active)
            VALUES('usr_fake_iris','MAIL-AI-OWN','owner',1,1)""")
        self.conn.execute("""INSERT INTO email_account_signatures(
            account_id,signature_text,signature_html,show_logo,
            version,updated_by_user_id,updated_at)
            VALUES('MAIL-AI-OWN','Best regards, Synthetic Sales',
                  '<div>Best regards, Synthetic Sales</div>',0,
                  1,'usr_fake_iris','2026-11-03 09:00:00')""")
        self.conn.execute("""INSERT INTO events(
            id,customer_id,channel,direction,event_type,subject,body,
            occurred_at_bj)
            VALUES('EVT-AI-MODAL','CUS-IRIS','email','in','客户回复',
                 'Re: Synthetic additives','Please specify grades',
                 '2026-11-03 13:00:00')""")
        self.conn.execute("""INSERT INTO email_inbound(
            id,event_id,customer_id,mailbox_account_id,
            message_id,from_addr,to_json,cc_json,references_json,
            kind,match_status,body_truncated,
            imap_folder,imap_uidvalidity,imap_uid,
            attachments_json,created_at,updated_at)
            VALUES('INB-AI-MODAL','EVT-AI-MODAL','CUS-IRIS',
                 'MAIL-AI-OWN','<synthetic-reply@example.test>',
                 'buyer@example.test','["synthetic-iris@example.test"]',
                 '["buyer-purchasing@example.test"]','[]','reply',
                 'applied',0,'INBOX','1','22','[]',
                 '2026-11-03 13:00:00','2026-11-03 13:00:00')""")
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,event_id,action,note,kind,task_type,
            status,worker_state,is_send,assigned_user_id)
            VALUES('TASK-AI-MODAL','CUS-IRIS','EVT-AI-MODAL',
                 'Review synthetic new reply','【客户新回复待处理】',
                 'action','reply_review','open','pending',0,
                 'usr_fake_iris')""")
        self.conn.commit()
        url="/api/email-inbound/INB-AI-MODAL/analyze"
        with (patch.object(PERSONAL.PROVIDER,"provider_status",
                           return_value={"configured":True,"enabled":True}),
              patch.object(PERSONAL.REPLY_AI,"analyze_inbound",
                           return_value={"status":"needs_review",
                                         "created_draft":False,
                                         "reply_outbox_id":None}) as ai):
            detail=self.get("/api/reply-review/tasks/TASK-AI-MODAL")
            self.assertEqual(detail.status_code,200,detail.text)
            self.assertTrue(detail.json()["capabilities"]
                            ["can_generate_email_draft"])
            foreign=self.send(url,{"create_draft":True},uid="usr_alex")
            self.assertEqual(foreign.status_code,403,foreign.text)
            ai.assert_not_called()
            blocked=self.send(url,{"create_draft":False})
            self.assertEqual(blocked.status_code,422,blocked.text)
            ai.assert_not_called()
            accepted=self.send(url,{"create_draft":True})
            self.assertEqual(accepted.status_code,200,accepted.text)
            self.assertTrue(accepted.json()["ok"])
            self.assertEqual(accepted.json()["analysis"]["status"],"needs_review")
            self.assertFalse(accepted.json()["email_sent"])
            ai.assert_called_once()
            self.assertEqual(ai.call_args.args[1],"INB-AI-MODAL")
            self.assertEqual(ai.call_args.kwargs["actor"],"usr_fake_iris")
        # A forged To/CC is rejected before the model is even called.
        self.conn.execute("""UPDATE email_inbound
             SET to_json='["alex@example.test"]',cc_json='[]'
             WHERE id='INB-AI-MODAL'""")
        self.conn.commit()
        with (patch.object(PERSONAL.PROVIDER,"provider_status",
                           return_value={"configured":True,"enabled":True}),
              patch.object(PERSONAL.REPLY_AI,"analyze_inbound",
                           side_effect=AssertionError("Unsafe AI prompt")) as ai):
            self.assertFalse(self.get(
                "/api/reply-review/tasks/TASK-AI-MODAL").json()
                ["capabilities"]["can_generate_email_draft"])
            denied=self.send(url,{"create_draft":True})
            self.assertEqual(denied.status_code,409,denied.text)
            ai.assert_not_called()
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_employee_does_not_report_recent_failed_worker_as_running(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute("""INSERT INTO worker_orchestrator_runs(
            id,mode,status,requested_by,started_at,finished_at,
            result_json,created_at,updated_at)
            VALUES('RUN-FAILED-FAKE','execute','failed',
                   'orchestrator_background',?,?, '{}',?,?)""",
            (now,now,now,now))
        self.conn.commit()
        with patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING",
                                      "CRM_ORCHESTRATOR_ENABLED":"1"}):
            view=self.get("/api/runtime-control").json()
        self.assertTrue(view["automation_enabled"])
        self.assertFalse(view["proactive_workers"]["running"])
        self.assertFalse(view["whatsapp_send_enabled"])

    def test_employee_original_inbound_review_is_owner_scoped_and_actionable(self):
        import json
        self.conn.execute("""INSERT INTO crm_users(
            id,username,display_name,role,status) VALUES(
            'usr_other_staff','other@lanjingchemical.com',
            'Other Synthetic Staff','sales','active')""")
        for aid,uid,address in (
                ("mail_iris_fake","usr_fake_iris","iris@lanjingchemical.com"),
                ("mail_other_fake","usr_other_staff","other@lanjingchemical.com")):
            self.conn.execute("""INSERT INTO channel_accounts(
                id,company_id,channel,address_normalized,
                verification_status,enabled)
                VALUES(?,'LANJING','email',?,'verified',1)""",(aid,address))
            self.conn.execute("""INSERT INTO user_channel_bindings(
                user_id,account_id,permission,is_default,active)
                VALUES(?,'mail_iris_fake','owner',1,1)"""
                if uid=="usr_fake_iris" else """INSERT INTO user_channel_bindings(
                user_id,account_id,permission,is_default,active)
                VALUES(?,'mail_other_fake','owner',1,1)""",(uid,))
            self.conn.execute("""INSERT INTO email_account_inbound_review(
                account_id,stream,folder,uidvalidity,uid,reason,evidence_json)
                VALUES(?,'replies','INBOX','synthetic-uidvalidity',11,
                       'missing_verified_thread',?)""",
                (aid,json.dumps({"subject":"A fictional inquiry from "+address,
                 "from_addr":"fake-buyer@example.test","kind":"reply",
                 "body_text":"Sensitive fictional body must not be exposed in header API"})))
        for uid,sender in ((13,"alex@lanjingchemical.com"),
                           (14,"notification@email.meta.com")):
            self.conn.execute("""INSERT INTO email_account_inbound_review(
                account_id,stream,folder,uidvalidity,uid,reason,evidence_json)
                VALUES('mail_iris_fake','replies','INBOX','synthetic-uidvalidity',?,
                       'misclassified_non_customer',?)""",
                (uid,json.dumps({"kind":"reply","from_addr":sender,"subject":"Internal/system notice"})))
        # Many newer historical audit-only records must not hide an older
        # actionable review behind an SQL LIMIT applied too early.
        for item_uid in range(100,145):
            self.conn.execute("""INSERT INTO email_account_inbound_review(
                account_id,stream,folder,uidvalidity,uid,reason,evidence_json,
                created_at)
                VALUES('mail_iris_fake','bounces','INBOX',
                       'synthetic-uidvalidity',?,'non_target_audit',?,
                       '2026-11-05 12:00:00')""",
                (item_uid,json.dumps({"kind":"ignored"})))
        self.conn.commit()
        owner=self.get("/api/email-accounts/mail_iris_fake/inbound-review")
        self.assertEqual(owner.status_code,200,owner.text)
        self.assertEqual(len(owner.json()["items"]),1)
        self.assertNotIn("body_text",owner.text)
        self.assertNotIn("other@lanjingchemical.com",owner.text)
        # Known non-target classifications remain audit evidence but do not
        # inflate the actionable pending-review badge.
        self.conn.execute("""INSERT INTO email_account_inbound_review(
            account_id,stream,folder,uidvalidity,uid,reason,evidence_json)
            VALUES('mail_iris_fake','bounces','INBOX','synthetic-uidvalidity',12,
                   'non_target_stream_receipt',?)""",
            (json.dumps({"kind":"ignored"}),))
        self.conn.commit()
        self.assertEqual(self.get("/api/email-accounts/mine").json()
            ["accounts"][0]["pending_inbound_review"],1)
        # M716: an unassigned historical review is still visible to its
        # verified mailbox owner, without mutating assignment or customers.
        self.assertEqual(
            [item["uid"] for item in
             self.get("/api/email-inbound/assigned").json()["items"]],[11])
        self.assertEqual(self.get("/api/email-inbound/transfer-users").status_code,200)
        self.assertEqual(self.get(
            "/api/email-accounts/mail_other_fake/inbound-review").status_code,403)
        self.assertEqual(self.get(
            "/api/email-accounts/mail_other_fake/inbound-review/candidates"
            "?stream=replies&folder=INBOX&uidvalidity=synthetic-uidvalidity&uid=11"
            ).status_code,403)
        decision={"stream":"replies","folder":"INBOX",
            "uidvalidity":"synthetic-uidvalidity","uid":11,
            "action":"ignore","reason":"Synthetic unrelated mail"}
        wrong=self.send(
            "/api/email-accounts/mail_other_fake/inbound-review/decide",
            decision)
        self.assertEqual(wrong.status_code,403,wrong.text)
        self.assertEqual(self.conn.execute("""SELECT status FROM
            email_account_inbound_review WHERE account_id='mail_other_fake'
            """).fetchone()[0],"needs_review")
        result=self.send(
            "/api/email-accounts/mail_iris_fake/inbound-review/decide",decision)
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()["action"],"ignore")
        self.assertEqual(self.get(
            "/api/email-accounts/mail_iris_fake/inbound-review").json()["items"],[])
        self.assertEqual(self.get("/api/email-accounts/mine").json()
            ["accounts"][0]["pending_inbound_review"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0],1)  # preexisting fixture only
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_m638_original_customer_detail_owner_edit_permissions_and_nested_panels(self):
        other=self.get("/api/customers/CUS-FAKE")
        own=self.get("/api/customers/CUS-IRIS")
        self.assertEqual(other.status_code,200,other.text[:300])
        self.assertEqual(own.status_code,200,own.text[:300])
        self.assertFalse(other.json()["customer"]["employee_policy"]["can_edit_customer"])
        self.assertTrue(own.json()["customer"]["employee_policy"]["can_edit_customer"])
        self.assertFalse(own.json()["customer"]["employee_policy"]["can_send_email"])
        for cid in ("CUS-FAKE","CUS-IRIS"):
            for suffix in ("timeline", "email-outbox?active_only=1", "p1-history", "changes"):
                path=f"/api/customers/{cid}/{suffix}"
                res=self.get(path)
                self.assertEqual(res.status_code,200,(path,res.text[:250]))
            path=f"/api/v3/customers/{cid}/opportunity-cards"
            op=self.get(path)
            self.assertEqual(op.status_code,200,op.text[:250])
            self.assertEqual(op.json()["items"],[])
        for path in ("/api/customers/CUS-NOT-FOUND/email-outbox",
                     "/api/customers/CUS-NOT-FOUND/changes",
                     "/api/v3/customers/CUS-NOT-FOUND/opportunity-cards"):
            self.assertEqual(self.get(path).status_code,404)

    def test_v3_original_opportunity_creation_edit_and_stage_have_same_owner_contract(self):
        import json
        def signed(method,path,payload=None,uid="usr_fake_iris"):
            raw=json.dumps(payload or {},ensure_ascii=False).encode()
            headers=AUTH.make_headers(method,path,raw,uid,SIGNING_KEY)
            return self.client.request(method,path,content=raw,
                headers={**headers,"Content-Type":"application/json"})
        def create(cid,uid):
            return signed("POST",f"/api/v3/customers/{cid}/opportunities",{
                "title":"Synthetic AO-168 grade evaluation",
                "product_codes":[],"application":"Fictional polymer process",
                "demand_summary":"Only synthetic requirements",
                "priority":"high","next_action":"Confirm synthetic specification"},uid)
        stages=self.get("/api/v3/opportunity-stages")
        self.assertEqual(stages.status_code,200,stages.text)
        self.assertIn("won",[r["value"] for r in stages.json()["stages"]])
        foreign=create("CUS-FAKE","usr_fake_iris")
        self.assertEqual(foreign.status_code,403,foreign.text)
        own=create("CUS-IRIS","usr_fake_iris")
        self.assertEqual(own.status_code,200,own.text)
        oid=own.json()["id"]
        self.assertEqual(own.json()["customer_id"],"CUS-IRIS")
        other=create("CUS-FAKE","usr_alex")
        self.assertEqual(other.status_code,200,other.text)
        other_id=other.json()["id"]
        read=self.get(f"/api/v3/opportunities/{oid}?card=true")
        self.assertEqual(read.status_code,200,read.text)
        self.assertEqual(read.json()["stage_label"],"新商机")
        self.assertEqual(read.json()["samples"],[])
        self.assertTrue(read.json()["employee_can_edit"])
        shared=self.get(f"/api/v3/opportunities/{other_id}?card=true")
        self.assertEqual(shared.status_code,200,shared.text)
        self.assertFalse(shared.json()["employee_can_edit"])
        owner_cards=self.get("/api/v3/customers/CUS-IRIS/opportunity-cards")
        self.assertTrue(owner_cards.json()["items"][0]["employee_can_edit"])
        wrong_patch=signed("PATCH",f"/api/v3/opportunities/{other_id}",{
            "stage":"qualified","reason":"Unauthorized status update"})
        self.assertEqual(wrong_patch.status_code,403,wrong_patch.text)
        patch_owner=signed("PATCH",f"/api/v3/opportunities/{oid}",{
            "demand_summary":"Synthetic demand revised",
            "next_action":"Discuss technical acceptance",
            "reason":"Synthetic edited opportunity"})
        self.assertEqual(patch_owner.status_code,200,patch_owner.text)
        self.assertEqual(patch_owner.json()["demand_summary"],
                         "Synthetic demand revised")
        lost_without_reason=signed("PATCH",f"/api/v3/opportunities/{oid}",{
            "stage":"lost","reason":"Fictional closure"})
        self.assertEqual(lost_without_reason.status_code,400,lost_without_reason.text)
        closed=signed("PATCH",f"/api/v3/opportunities/{oid}",{
            "stage":"lost","closed_reason":"Synthetic project shelved",
            "reason":"Synthetic explicit loss"})
        self.assertEqual(closed.status_code,200,closed.text)
        self.assertTrue(closed.json()["is_closed"])
        reopened=signed("PATCH",f"/api/v3/opportunities/{oid}",{
            "stage":"qualified","reason":"Reopen synthetic scenario"})
        self.assertEqual(reopened.status_code,200,reopened.text)
        self.assertFalse(reopened.json()["is_closed"])
        self.assertIsNone(reopened.json()["closed_reason"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertGreater(self.conn.execute(
            """SELECT COUNT(*) FROM change_log WHERE entity='sales_opportunities'
               AND actor='usr_fake_iris'""").fetchone()[0],1)

    def test_v3_sample_tracking_uses_actual_cards_without_cross_account_writes(self):
        import json
        self.conn.execute("""INSERT INTO products(code,name,category,source)
            VALUES('AO-168','Synthetic antioxidant 168','ANTIOXIDANTS','test')""")
        self.conn.commit()
        path="/api/v3/customers/CUS-IRIS/opportunities"
        initial=self.send(path,{
            "title":"Synthetic sample testing",
            "application":"Fake polymer coating",
            "stage":"quote_sample"})
        self.assertEqual(initial.status_code,200,initial.text)
        oid=initial.json()["id"]
        sid="SMP-FAKE-OWN"
        self.conn.execute("""INSERT INTO opportunity_samples(
            id,opportunity_id,customer_id,product_code,status,note,
            created_at,updated_at)
            VALUES(?,?,?,'AO-168','awaiting_shipment_confirmation',
                 'Fictional requested sample','2026-11-03 12:00:00',
                 '2026-11-03 12:00:00')""",(sid,oid,"CUS-IRIS"))
        self.conn.commit()
        cards=self.get("/api/v3/customers/CUS-IRIS/opportunity-cards")
        self.assertEqual(cards.status_code,200,cards.text)
        self.assertEqual(cards.json()["items"][0]["samples"][0]["id"],sid)
        samples=self.get(f"/api/v3/opportunities/{oid}/samples")
        self.assertEqual(samples.status_code,200,samples.text)
        self.assertEqual(samples.json()["total"],1)
        def act(stage,payload,uid="usr_fake_iris"):
            url=f"/api/v3/samples/{sid}/{stage}"
            raw=json.dumps(payload).encode()
            headers=AUTH.make_headers("POST",url,raw,uid,SIGNING_KEY)
            return self.client.post(url,content=raw,headers={
                **headers,"Content-Type":"application/json"})
        denied=act("shipment",{
            "courier":"Fake courier","shipped_at":"2026-11-03 12:00:00"},
            uid="usr_alex")
        self.assertEqual(denied.status_code,403,denied.text)
        no_evidence=act("shipment",{"shipped_at":"2026-11-03 12:00:00"})
        self.assertEqual(no_evidence.status_code,400,no_evidence.text)
        early=act("delivery",{
            "delivered_at":"2026-11-04 12:00:00"})
        self.assertEqual(early.status_code,409,early.text)
        shipped=act("shipment",{
            "courier":"Synthetic Courier","tracking_no":"FAKE123",
            "shipped_at":"2026-11-03 12:00:00"})
        self.assertEqual(shipped.status_code,200,shipped.text)
        self.assertEqual(shipped.json()["sample"]["status"],"shipped")
        repeated=act("shipment",{
            "courier":"Synthetic Courier","tracking_no":"FAKE123",
            "shipped_at":"2026-11-03 12:00:00"})
        self.assertEqual(repeated.status_code,409,repeated.text)
        before_shipped=act("delivery",{
            "delivered_at":"2026-11-02 12:00:00"})
        self.assertEqual(before_shipped.status_code,400,before_shipped.text)
        delivered=act("delivery",{
            "delivered_at":"2026-11-04 12:00:00",
            "feedback_after_days":7})
        self.assertEqual(delivered.status_code,200,delivered.text)
        self.assertEqual(delivered.json()["sample"]["status"],"delivered")
        self.assertEqual(self.conn.execute(
            "SELECT feedback_due_at FROM opportunity_samples WHERE id=?",
            (sid,)).fetchone()[0],"2026-11-11 10:00:00")
        wrong_feedback=act("feedback-complete",{
            "note":"Synthetic feedback"},uid="usr_alex")
        self.assertEqual(wrong_feedback.status_code,403,wrong_feedback.text)
        finished=act("feedback-complete",{"note":"Synthetic feedback recorded"})
        self.assertEqual(finished.status_code,200,finished.text)
        self.assertEqual(finished.json()["sample"]["status"],"completed")
        self.assertEqual(act("feedback-complete",{
            "note":"Repeat"}).status_code,409)
        card_after=self.get("/api/v3/customers/CUS-IRIS/opportunity-cards")
        self.assertEqual(card_after.json()["items"][0]["samples"][0]["status"],
                         "completed")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_shared_frontend_enables_verified_profile_and_v3_actions_by_owner(self):
        source=self.get("/app.js").text
        self.assertIn('function applyEmployeeCustomerPermissions(c)',source)
        # Previously these stayed in the ALWAYS-DISABLED list, even though
        # their signed API routes had already passed back-end tests.
        begin=source.index("  const blocked = [",source.index(
            "function applyEmployeeCustomerPermissions(c)"))
        split=source.index("  if (!policy.can_edit_customer) blocked.push(",begin)
        end=source.index("  if (!policy.can_manage_email) blocked.push(",split)
        unconditional=source[begin:split]
        owner_only=source[split:end]
        for selector in ("#btnProfileAdd","#btnProfileEdit",
                         "#btnAddOpportunity","[data-edit-opportunity]",
                         "[data-stage-opportunity]","[data-sample-shipment]",
                         "[data-sample-delivery]","[data-sample-feedback]"):
            self.assertNotIn(selector,unconditional)
            self.assertIn(selector,owner_only)
        self.assertRegex(self.get("/").text, r'/app\.js\?v=\d+')

    def test_signed_manual_email_and_wa_notes_never_become_verified_reply_or_send(self):
        import json
        def patch_event(eid,data,uid="usr_fake_iris"):
            path=f"/api/events/{eid}"
            raw=json.dumps({"data":data,"reason":"Synthetic label maintenance"}).encode()
            headers=AUTH.make_headers("PATCH",path,raw,uid,SIGNING_KEY)
            return self.client.patch(path,content=raw,headers={
                **headers,"Content-Type":"application/json"})
        self.conn.execute("""INSERT INTO tasks(id,customer_id,action,status,
            kind,task_type,worker_state,is_send,assigned_user_id)
            VALUES('TSK-WAIT-MANUAL','CUS-IRIS','Wait for actual verified reply',
            'open','follow_up','no_reply_followup','manual_only',0,
            'usr_fake_iris')""")
        self.conn.commit()
        first=self.send("/api/customers/CUS-IRIS/events",{
            "channel":"email","direction":"in","event_type":"客户回复",
            "occurred_at_bj":"2026-11-04 09:00:00",
            "subject":"Re: synthetic polymer additives",
            "body":"Fake buyer said please send a quote",
            "create_task":True,
            "task_action":"Manual check buyer reply provenance",
            "task_due":"2026-11-07 10:00:00"})
        self.assertEqual(first.status_code,200,first.text)
        body=first.json()
        self.assertFalse(body["verified_reply"])
        self.assertFalse(body["verified_send"])
        self.assertFalse(body["status_changed"])
        self.assertIsNone(body["reply_task"])
        self.assertIsNone(body["context_invalidation"])
        self.assertEqual(body["closed_no_reply_tasks"],[])
        event=dict(self.conn.execute("""SELECT channel,event_type,source,
            direction,subject,summary FROM events WHERE id=?""",
            (body["event_id"],)).fetchone())
        self.assertEqual(event["channel"],"other")
        self.assertEqual(event["event_type"],"其他")
        self.assertEqual(event["direction"],"in")
        self.assertEqual(event["source"],
                         "signed_manual_private:usr_fake_iris:email")
        self.assertIn("未核验收发事实",event["subject"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-IRIS'").fetchone()[0],
            "准备")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-WAIT-MANUAL'"
            ).fetchone()[0],"open")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        next_task=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?",(body["task_id"],)).fetchone())
        self.assertEqual(next_task["assigned_user_id"],"usr_fake_iris")
        self.assertEqual(next_task["worker_state"],"manual_only")
        self.assertEqual(next_task["is_send"],0)
        self.assertEqual(next_task["status"],"open")
        own=self.get("/api/customers/CUS-IRIS/timeline").json()
        self.assertIn(body["event_id"],[e["id"] for e in own["events"]])
        foreign=self.get("/api/customers/CUS-IRIS/timeline",
                         uid="usr_alex").json()
        self.assertNotIn("Fake buyer said",str(foreign))
        self.assertNotIn(body["event_id"],str(foreign))
        search_own=self.get("/api/search?q=Fake%20buyer%20said").json()
        self.assertIn(body["event_id"],[x["id"] for x in search_own["items"]])
        search_other=self.get("/api/search?q=Fake%20buyer%20said",
                              uid="usr_alex").json()
        self.assertNotIn(body["event_id"],str(search_other))
        patch_result=patch_event(body["event_id"],{
            "batch":"Synthetic first batch","intent":"要资料"})
        self.assertEqual(patch_result.status_code,200,patch_result.text)
        self.assertEqual(self.conn.execute(
            "SELECT batch FROM events WHERE id=?",
            (body["event_id"],)).fetchone()[0],"Synthetic first batch")
        blocked=patch_event(body["event_id"],{"event_type":"客户回复"})
        self.assertEqual(blocked.status_code,422,blocked.text)
        blocked_other=patch_event(body["event_id"],{
            "batch":"Forgeries"},uid="usr_alex")
        self.assertEqual(blocked_other.status_code,403,blocked_other.text)
        wa=self.send("/api/customers/CUS-IRIS/events",{
            "channel":"whatsapp","direction":"out","event_type":"跟进",
            "occurred_at_bj":"2026-11-04 09:05:00",
            "subject":"Synthetic WA transcript",
            "body":"Fake outbound WhatsApp - no real send"})
        self.assertEqual(wa.status_code,200,wa.text)
        e=self.conn.execute("SELECT channel,source,event_type FROM events WHERE id=?",
             (wa.json()["event_id"],)).fetchone()
        self.assertEqual(tuple(e),("other",
                    "signed_manual_private:usr_fake_iris:whatsapp","其他"))
        self.assertNotIn(wa.json()["event_id"],str(
            self.get("/api/customers/CUS-IRIS/timeline",uid="usr_alex").json()))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_signed_manual_whatsapp_body_and_time_can_be_added_only_by_owner(self):
        import json
        create_path="/api/customers/CUS-IRIS/events"
        first={"channel":"whatsapp","direction":"out","event_type":"首次联系",
               "summary":"Customer says sent on the example date, exact time unknown",
               "subject":"Synthetic WhatsApp introduction"}
        raw=json.dumps(first).encode()
        response=self.client.post(create_path,content=raw,headers={
            **AUTH.make_headers("POST",create_path,raw,"usr_fake_iris",SIGNING_KEY),
            "Content-Type":"application/json"})
        self.assertEqual(response.status_code,200,response.text)
        eid=response.json()["event_id"]

        def amend(data,uid="usr_fake_iris"):
            path=f"/api/events/{eid}"
            payload=json.dumps({"data":data,
                "reason":"Human-supplied WhatsApp transcript amendment"}).encode()
            return self.client.patch(path,content=payload,headers={
                **AUTH.make_headers("PATCH",path,payload,uid,SIGNING_KEY),
                "Content-Type":"application/json"})

        # Only a user-supplied transcript, not an inferred draft or SMTP receipt.
        content="Hi Test Buyer, this is our genuine *synthetic* test transcript."
        changed=amend({"body":content,"occurred_at_bj":"2026-11-10T15:12",
                       "occurred_at_local":"2026-11-10T14:12"})
        self.assertEqual(changed.status_code,200,changed.text)
        self.assertFalse(changed.json()["verified_send"])
        self.assertFalse(changed.json()["verified_reply"])
        row=dict(self.conn.execute(
            "SELECT body,occurred_at_bj,occurred_at_local,channel,source FROM events WHERE id=?",
            (eid,)).fetchone())
        self.assertEqual(row["body"],content)
        self.assertEqual(row["occurred_at_bj"],"2026-11-10 15:12:00")
        self.assertEqual(row["occurred_at_local"],"2026-11-10 14:12:00")
        self.assertEqual(row["channel"],"other")
        self.assertEqual(row["source"],"signed_manual_private:usr_fake_iris:whatsapp")
        timeline=self.get("/api/customers/CUS-IRIS/timeline").json()
        visible=next(x for x in timeline["events"] if x["id"]==eid)
        self.assertEqual(visible["body"],content)
        fields={r[0] for r in self.conn.execute(
            "SELECT field FROM change_log WHERE entity='events' AND entity_id=?",
            (eid,)).fetchall()}
        self.assertTrue({"body","occurred_at_bj","occurred_at_local"}.issubset(fields))
        self.assertEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-IRIS'").fetchone()[0],"准备")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0)

        for bad in ({"occurred_at_bj":"not-a-date"},
                    {"occurred_at_bj":"2026-11-10T15:12+08:00"},
                    {"body":"x"*20001},
                    {"body":2}, {"update_status":"已回复"},
                    {"event_type":"已发送"}):
            denied=amend(bad)
            self.assertEqual(denied.status_code,422,(bad,denied.text))
        self.assertEqual(amend({"body":"Spoofed"},uid="usr_alex").status_code,403)
        self.assertEqual(self.conn.execute(
            "SELECT body FROM events WHERE id=?",(eid,)).fetchone()[0],content)
        # A correction to unknown time is explicitly allowed, and is not
        # replaced with CRM created_at by the API.
        cleared=amend({"occurred_at_bj":None})
        self.assertEqual(cleared.status_code,200,cleared.text)
        self.assertIsNone(self.conn.execute(
            "SELECT occurred_at_bj FROM events WHERE id=?",(eid,)).fetchone()[0])

        self.conn.execute("""INSERT INTO events(id,customer_id,channel,direction,
            source,body) VALUES('EVT-OLD-MANUAL','CUS-IRIS','other','out',
            '手工登记','Legacy untouched content')""")
        self.conn.commit()
        legacy_path="/api/events/EVT-OLD-MANUAL"
        payload=json.dumps({"data":{"body":"Should be blocked"}}).encode()
        legacy=self.client.patch(legacy_path,content=payload,headers={
            **AUTH.make_headers("PATCH",legacy_path,payload,"usr_fake_iris",SIGNING_KEY),
            "Content-Type":"application/json"})
        self.assertEqual(legacy.status_code,409,legacy.text)

    def test_unified_communication_maintenance_preserves_verified_email_and_private_notes(self):
        import json
        def patch_maintenance(eid,payload,uid="usr_fake_iris"):
            path=f"/api/events/{eid}/maintenance"
            raw=json.dumps(payload).encode()
            return self.client.patch(path,content=raw,headers={
                **AUTH.make_headers("PATCH",path,raw,uid,SIGNING_KEY),
                "Content-Type":"application/json"})

        # Simulate an already-verified outbound email in a temporary DB.
        self.conn.execute("""INSERT INTO events(
            id,customer_id,channel,direction,event_type,source,subject,body,
            occurred_at_bj,created_at)
            VALUES('EVT-CHANNEL-MAIL','CUS-IRIS','email','out',
            '首轮开发','Synthetic verified mailbox','Real sent message',
            'Original immutable email body','2026-11-10 13:01:00',
            '2026-11-10 13:01:01')""")
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,status,crm_event_id,to_addr,created_at)
            VALUES('EML-CHANNEL-MAIL','CUS-IRIS','sent',
            'EVT-CHANNEL-MAIL','fictitious@example.test','2026-11-10 13:01:01')""")
        self.conn.commit()
        start=self.get("/api/customers/CUS-IRIS/timeline").json()
        self.assertIn("EVT-CHANNEL-MAIL",[e["id"] for e in start["events"]])
        result=patch_maintenance("EVT-CHANNEL-MAIL",{
            "note":"Synthetic purchasing correction - no email was resent",
            "reason":"User-supplied contextual correction"})
        self.assertEqual(result.status_code,200,result.text)
        self.assertTrue(result.json()["note_added"])
        self.assertFalse(result.json()["verified_send"])
        self.assertFalse(result.json()["status_changed"])
        revised=patch_maintenance("EVT-CHANNEL-MAIL",{
            "data":{"body":"Forgery of actual mail"},
            "note":"Should be rolled back"})
        self.assertEqual(revised.status_code,409,revised.text)
        email=self.conn.execute("""SELECT body,occurred_at_bj,source FROM events
            WHERE id='EVT-CHANNEL-MAIL'""").fetchone()
        self.assertEqual(email["body"],"Original immutable email body")
        self.assertEqual(email["occurred_at_bj"],"2026-11-10 13:01:00")
        self.assertEqual(email["source"],"Synthetic verified mailbox")
        after=self.get("/api/customers/CUS-IRIS/timeline").json()
        mail=next(e for e in after["events"] if e["id"]=="EVT-CHANNEL-MAIL")
        self.assertEqual(len(mail["communication_notes"]),1)
        self.assertIn("purchasing correction",mail["communication_notes"][0]["body"])
        other=self.get("/api/customers/CUS-IRIS/timeline",uid="usr_alex").json()
        shared=next(e for e in other["events"] if e["id"]=="EVT-CHANNEL-MAIL")
        self.assertEqual(shared["communication_notes"],[])
        self.assertEqual(patch_maintenance("EVT-CHANNEL-MAIL",
            {"note":"Not the current owner"},uid="usr_alex").status_code,403)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='events' AND entity_id=? AND field=?",
            ("EVT-CHANNEL-MAIL","communication_context_note")).fetchone()[0],1)

        # The exact same editor also accepts user-owned manual LinkedIn notes.
        path="/api/customers/CUS-IRIS/events"
        obj={"channel":"linkedin","direction":"out","event_type":"首次联系",
             "body":"Synthetic first connection"}
        raw=json.dumps(obj).encode()
        created=self.client.post(path,content=raw,headers={
            **AUTH.make_headers("POST",path,raw,"usr_fake_iris",SIGNING_KEY),
            "Content-Type":"application/json"})
        self.assertEqual(created.status_code,200,created.text)
        eid=created.json()["event_id"]
        update=patch_maintenance(eid,{
            "data":{"body":"Corrected synthetic introduction",
                    "summary":"Manually entered and unverified",
                    "occurred_at_bj":"2026-11-10T17:20",
                    "contact_id":None},
            "note":"Contact asked about stabilizer specs"})
        self.assertEqual(update.status_code,200,update.text)
        self.assertFalse(update.json()["verified_reply"])
        row=self.conn.execute("SELECT body,source,occurred_at_bj FROM events WHERE id=?",
                              (eid,)).fetchone()
        self.assertEqual(row["body"],"Corrected synthetic introduction")
        self.assertIn("signed_manual_public:",row["source"])
        self.assertEqual(row["occurred_at_bj"],"2026-11-10 17:20:00")
        updated=next(e for e in self.get("/api/customers/CUS-IRIS/timeline").json()
                     ["events"] if e["id"]==eid)
        self.assertEqual(len(updated["communication_notes"]),1)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-IRIS'").fetchone()[0],"准备")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0)

    def test_original_alex_customer_timeline_and_maintenance_use_same_generic_contract(self):
        import app as LEGACY
        import router_write as WRITE
        import communication_record_maintenance as COMM
        def db_connection():
            con=sqlite3.connect(self.path)
            con.row_factory=sqlite3.Row
            con.execute("PRAGMA foreign_keys=ON")
            return con
        self.conn.execute("""INSERT INTO events(
            id,customer_id,channel,direction,event_type,source,subject,body,
            occurred_at_bj) VALUES('EVT-ALEX-CANONICAL','CUS-FAKE','email',
            'out','首轮开发','synthetic mailbox', 'Unchanged original subject',
            'Immutable original contents','2026-11-10 12:10:00')""")
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,status,crm_event_id,to_addr)
            VALUES('EML-ALEX-CANONICAL','CUS-FAKE','sent',
            'EVT-ALEX-CANONICAL','synthetic@example.test')""")
        self.conn.commit()
        with patch.object(WRITE,"get_conn",side_effect=db_connection):
            note=WRITE.maintain_event("EVT-ALEX-CANONICAL",COMM.MaintenanceIn(
                note="Alex's manually recorded clarification",
                reason="Synthetic customer context only"))
        self.assertTrue(note["ok"])
        self.assertFalse(note["status_changed"])
        with patch.object(LEGACY,"get_conn",side_effect=db_connection):
            result=LEGACY.timeline("CUS-FAKE")
        row=next(e for e in result["events"] if e["id"]=="EVT-ALEX-CANONICAL")
        self.assertEqual(row["body"],"Immutable original contents")
        self.assertEqual(len(row["communication_notes"]),1)
        self.assertIn("clarification",row["communication_notes"][0]["body"])
        with patch.object(WRITE,"get_conn",side_effect=db_connection):
            with self.assertRaises(Exception) as error:
                WRITE.maintain_event("EVT-ALEX-CANONICAL",COMM.MaintenanceIn(
                    data={"occurred_at_bj":"2026-11-10T13:11"}))
        self.assertIn("409",str(error.exception))
        self.assertEqual(self.conn.execute(
            "SELECT body FROM events WHERE id='EVT-ALEX-CANONICAL'").fetchone()[0],
            "Immutable original contents")

    def test_manual_interaction_rejects_spoofed_status_send_and_other_customer_contacts(self):
        self.conn.execute("""INSERT INTO contacts(id,customer_id,name,email)
            VALUES('CON-OTHER-MANUAL','CUS-FAKE','Fake other owner',
                   'fake@example.test')""")
        self.conn.commit()
        path="/api/customers/CUS-IRIS/events"
        baseline={"channel":"email","direction":"in",
            "event_type":"客户回复","occurred_at_bj":"2026-11-04 10:00:00",
            "subject":"Fake inquiry"}
        cases=(
            {**baseline,"update_status":"已回复"},
            {**baseline,"create_task":True,"task_action":"Send email",
             "task_is_send":True},
            {**baseline,"contact_id":"CON-OTHER-MANUAL"},
            {**baseline,"occurred_at_bj":"not-a-date"},
            {**baseline,"create_task":True,"task_action":""},
        )
        for payload in cases:
            response=self.send(path,payload)
            self.assertIn(response.status_code,(409,422),response.text)
        foreign=self.send("/api/customers/CUS-FAKE/events",baseline)
        self.assertEqual(foreign.status_code,403,foreign.text)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM events WHERE source LIKE 'signed_manual_%'"
            ).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM tasks WHERE task_type='manual_interaction_next'"
            ).fetchone()[0],0)
        valid=self.send(path,baseline)
        self.assertEqual(valid.status_code,200,valid.text)
        duplicate=self.send(path,baseline)
        self.assertEqual(duplicate.status_code,409,duplicate.text)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM events WHERE source LIKE 'signed_manual_%'"
            ).fetchone()[0],1)
        self.assertEqual(self.get("/api/workbench").json()["counts"]
                         ["reply_pending"],0)

    def test_nonprivate_manual_phone_record_remains_company_shared_but_non_evidence(self):
        event=self.send("/api/customers/CUS-IRIS/events",{
            "channel":"phone","direction":"in","event_type":"客户回复",
            "occurred_at_bj":"2026-11-04 15:00:00",
            "subject":"Synthetic phone note","body":"Fake shared phone notes"})
        self.assertEqual(event.status_code,200,event.text)
        row=self.conn.execute(
            "SELECT channel,event_type,source FROM events WHERE id=?",
            (event.json()["event_id"],)).fetchone()
        self.assertEqual(tuple(row),("phone","其他",
                                   "signed_manual_public:usr_fake_iris:phone"))
        self.assertIn("Fake shared phone notes",str(
            self.get("/api/customers/CUS-IRIS/timeline",uid="usr_alex").json()))
        self.assertEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-IRIS'").fetchone()[0],
            "准备")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_reply_analysis").fetchone()[0],0)

    def test_original_alex_manual_event_and_employee_route_share_one_safe_engine(self):
        # Old Alex backend still uses the original browser endpoint; its
        # new manual event must have the same strict no-evidence contract.
        import app as LEGACY
        import router_write as WRITE
        def legacy_conn():
            conn=sqlite3.connect(self.path)
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        with patch.object(LEGACY,"get_conn",side_effect=legacy_conn):
            legacy=LEGACY.create_event("CUS-FAKE",LEGACY.EventIn(
                channel="email",direction="in",event_type="客户回复",
                occurred_at_bj="2026-11-04 17:00:00",
                subject="Old original Alex manual reply",
                body="Manual note cannot be an IMAP receipt"))
        self.assertEqual(legacy["record_type"],"manual_unverified")
        from fastapi import HTTPException
        with patch.object(LEGACY,"get_conn",side_effect=legacy_conn):
            with self.assertRaises(HTTPException) as denied:
                LEGACY.create_event("CUS-IRIS",LEGACY.EventIn(
                    channel="phone",direction="in",
                    occurred_at_bj="2026-11-04 17:02:00",
                    subject="Other owner's fictional customer"))
        self.assertEqual(denied.exception.status_code,403)
        old=self.conn.execute("""SELECT channel,event_type,source FROM events
            WHERE id=?""",(legacy["event_id"],)).fetchone()
        self.assertEqual(tuple(old),("other","其他",
                                    "signed_manual_private:usr_alex:email"))
        self.assertNotIn("Manual note cannot be an IMAP receipt",
            str(self.get("/api/customers/CUS-FAKE/timeline").json()))
        self.assertIn("Manual note cannot be an IMAP receipt",
            str(self.get("/api/customers/CUS-FAKE/timeline",uid="usr_alex").json()))
        with patch.object(WRITE,"get_conn",side_effect=legacy_conn):
            result=WRITE.patch_event(legacy["event_id"],WRITE.EventPatch(
                data={"batch":"Legacy first batch","intent":"要资料"},
                reason="Old UI manual provenance tag"))
        self.assertTrue(result["ok"],result)
        self.assertEqual(self.conn.execute(
            "SELECT batch FROM events WHERE id=?",
            (legacy["event_id"],)).fetchone()[0],"Legacy first batch")
        # Source hash includes customer and author: identical human notes
        # for two *different* customers must both be retained.
        base={"channel":"phone","direction":"out","event_type":"其他",
              "occurred_at_bj":"2026-11-04 18:00:00",
              "subject":"Same note in two accounts",
              "body":"Synthetic identical note"}
        person=self.send("/api/customers/CUS-IRIS/events",base)
        other=self.send("/api/customers/CUS-FAKE/events",base,uid="usr_alex")
        self.assertEqual(person.status_code,200,person.text)
        self.assertEqual(other.status_code,200,other.text)
        self.assertNotEqual(person.json()["event_id"],other.json()["event_id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        # Legacy Alex's original unscoped routes must not re-expose an Iris
        # private-channel manual transcript, even via fulltext FTS results.
        private=self.send("/api/customers/CUS-IRIS/events",{
            "channel":"whatsapp","direction":"in","event_type":"客户回复",
            "occurred_at_bj":"2026-11-04 20:00:00",
            "subject":"Sealed Iris interaction",
            "body":"Only Iris may view this manual transcript"})
        self.assertEqual(private.status_code,200,private.text)
        import router_views as LEGACY_VIEWS
        with patch.object(LEGACY,"get_conn",side_effect=legacy_conn):
            legacy_timeline=LEGACY.timeline("CUS-IRIS")
            self.assertNotIn(private.json()["event_id"],str(legacy_timeline))
        with patch.object(LEGACY_VIEWS,"get_conn",side_effect=legacy_conn):
            hidden=LEGACY_VIEWS.get_search(q="Only Iris may view",limit=60)
            self.assertNotIn(private.json()["event_id"],str(hidden))
            visible=LEGACY_VIEWS.get_search(q="Manual note cannot be an IMAP receipt",
                                            limit=60)
            self.assertIn(legacy["event_id"],str(visible))
        with patch.object(WRITE,"get_conn",side_effect=legacy_conn):
            context=WRITE.get_full("CUS-IRIS")
            self.assertNotIn(private.json()["event_id"],str(context))

    def test_manual_event_button_is_available_for_owner_only_and_status_send_disabled(self):
        source=self.get("/app.js").text
        begin=source.index("  const blocked = [",source.index(
            "function applyEmployeeCustomerPermissions(c)"))
        split=source.index("  if (!policy.can_edit_customer) blocked.push(",begin)
        end=source.index("  if (!policy.can_manage_email) blocked.push(",split)
        self.assertNotIn('"#btnAdd"',source[begin:split])
        self.assertIn('"#btnAdd"',source[split:end])
        self.assertIn('id="f_updstatus" type="checkbox" disabled',source)
        self.assertIn('id="f_task_send" type="checkbox" disabled',source)
        self.assertIn("task_is_send: false",source)
        self.assertIn("update_status: null",source)
        self.assertRegex(self.get("/").text, r'/app\.js\?v=\d+')

    def test_manual_bulk_employee_partial_idempotent_and_owner_safe(self):
        import json
        def bulk(cid,uid,events):
            path=f"/api/customers/{cid}/events/bulk"
            raw=json.dumps({"events":events},ensure_ascii=False).encode()
            auth=AUTH.make_headers("POST",path,raw,uid,SIGNING_KEY)
            return self.client.post(path,content=raw,
                headers={**auth,"Content-Type":"application/json"})
        a={"channel":"email","direction":"in","event_type":"客户回复",
           "occurred_at_bj":"2026-11-04 10:10:00",
           "subject":"Fake reply","body":"Fake buyer message","batch":"First"}
        b={"channel":"whatsapp","direction":"out","event_type":"跟进",
           "occurred_at_bj":"2026-11-04 10:30:00",
           "subject":"Unverified WA note"}
        c={"channel":"phone","direction":"in","event_type":"其他",
           "occurred_at_bj":"2026-11-04 11:00:00",
           "create_task":True,"task_action":"Manually review facts",
           "task_due":"2026-11-08 09:00:00"}
        batch=[a,a,b,{"channel":"invalid","direction":"in"},
               {"channel":"email","direction":"in","contact_id":"CON-UNKNOWN"},
               c,{"channel":"email","direction":"out","task_is_send":True}]
        first=bulk("CUS-IRIS","usr_fake_iris",batch)
        self.assertEqual(first.status_code,200,first.text)
        data=first.json()
        self.assertEqual((data["written"],data["duplicated"],data["failed"]),(3,1,3))
        self.assertEqual(data["duplicated_keys"],[1])
        self.assertEqual([item["index"] for item in data["errors"]],[3,4,6])
        self.assertFalse(data["verified_reply"])
        row=self.conn.execute(
            "SELECT channel,event_type,source,batch FROM events WHERE id=?",
            (data["event_ids"][0],)).fetchone()
        self.assertEqual(tuple(row),("other","其他",
            "signed_manual_private:usr_fake_iris:email","First"))
        task=self.conn.execute(
            "SELECT is_send,worker_state,assigned_user_id FROM tasks WHERE id=?",
            (data["task_ids"][0],)).fetchone()
        self.assertEqual(tuple(task),(0,"manual_only","usr_fake_iris"))
        self.assertEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-IRIS'").fetchone()[0],"准备")
        again=bulk("CUS-IRIS","usr_fake_iris",batch)
        self.assertEqual((again.json()["written"],again.json()["duplicated"],
                          again.json()["failed"]),(0,4,3))
        self.assertEqual(bulk("CUS-FAKE","usr_fake_iris",[a]).status_code,403)
        admin=bulk("CUS-FAKE","usr_alex",[a])
        self.assertEqual(admin.status_code,200,admin.text)
        self.assertEqual(admin.json()["written"],1)
        self.assertNotEqual(admin.json()["event_ids"][0],data["event_ids"][0])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_manual_note_edit_preserves_original_source_and_file_index(self):
        import json
        def request(method,path,payload=None,uid="usr_fake_iris"):
            data=json.dumps(payload or {},ensure_ascii=False).encode() if payload is not None else b""
            headers=AUTH.make_headers(method,path,data,uid,SIGNING_KEY)
            return self.client.request(method,path,content=data,headers={
                **headers,**({"Content-Type":"application/json"} if payload is not None else {})})
        first=self.send("/api/customers/CUS-IRIS/events",{
            "channel":"email","direction":"in","event_type":"客户回复",
            "occurred_at_bj":"2026-11-04 09:05:00",
            "subject":"Fictional research note",
            "body":"Synthetic conversation","attachments":["draft-tds.pdf"]})
        self.assertEqual(first.status_code,200,first.text)
        eid=first.json()["event_id"]
        before=self.conn.execute("""SELECT source,channel,event_type,
            subject,body,source_hash FROM events WHERE id=?""",(eid,)).fetchone()
        changed=request("PATCH",f"/api/events/{eid}",{
            "data":{"batch":"B1","intent":"索样","outcome":"Manual note only",
                    "attachments":["tds.pdf","memo.txt"],
                    "related_products":["AO-168"]}})
        self.assertEqual(changed.status_code,200,changed.text)
        row=self.conn.execute("SELECT * FROM events WHERE id=?",(eid,)).fetchone()
        self.assertEqual(tuple(row[x] for x in
            ("source","channel","event_type","subject","body","source_hash")),
            tuple(before))
        self.assertEqual((row["batch"],row["intent"]),("B1","索样"))
        self.assertEqual(json.loads(row["attachments"]),["tds.pdf","memo.txt"])
        invalid=request("PATCH",f"/api/events/{eid}",{
            "data":{"batch":"Not-committed","attachments":"not a list"}})
        self.assertEqual(invalid.status_code,422,invalid.text)
        self.assertEqual(self.conn.execute(
            "SELECT batch FROM events WHERE id=?",(eid,)).fetchone()[0],"B1")
        more=request("PATCH",f"/api/events/{eid}/attachments",{
            "mode":"add","files":["third.pdf"]})
        self.assertEqual(more.status_code,200,more.text)
        self.assertIn("third.pdf",more.json()["attachments"])
        self.assertEqual(request("PATCH",f"/api/events/{eid}/attachments",{
            "mode":"add","files":["fourth.pdf"]},uid="usr_alex").status_code,403)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_only_manual_event_owner_can_delete_and_verified_events_remain_immutable(self):
        import json
        def signed(method,path,data=None,uid="usr_fake_iris"):
            raw=json.dumps(data).encode() if data is not None else b""
            headers=AUTH.make_headers(method,path,raw,uid,SIGNING_KEY)
            if data is not None:headers["Content-Type"]="application/json"
            return self.client.request(method,path,content=raw,headers=headers)
        first=self.send("/api/customers/CUS-IRIS/events",{
            "channel":"whatsapp","direction":"in",
            "event_type":"客户回复","occurred_at_bj":"2026-11-04 09:10:00",
            "body":"Fictional private log"})
        self.assertEqual(first.status_code,200,first.text)
        eid=first.json()["event_id"]
        self.assertEqual(signed("DELETE",f"/api/events/{eid}",
                                uid="usr_alex").status_code,403)
        verified_id="EVT-FAKE-ALEX"
        for method,path,data in (
            ("PATCH",f"/api/events/{verified_id}",
             {"data":{"event_type":"客户回复"}}),
            ("PATCH",f"/api/events/{verified_id}/attachments",
             {"mode":"set","files":["manual.pdf"]}),
            ("DELETE",f"/api/events/{verified_id}",None),
        ):
            response=signed(method,path,data,uid="usr_alex")
            self.assertEqual(response.status_code,409,response.text)
        deleted=signed("DELETE",f"/api/events/{eid}")
        self.assertEqual(deleted.status_code,200,deleted.text)
        self.assertTrue(deleted.json()["verified_mail_unchanged"])
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM events WHERE id=?",(eid,)).fetchone())
        self.assertIsNone(self.conn.execute(
            "SELECT event_id FROM events_fts WHERE event_id=?",(eid,)).fetchone())
        self.assertIsNotNone(self.conn.execute(
            "SELECT id FROM events WHERE id=?",(verified_id,)).fetchone())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_original_ui_manual_history_buttons_and_atomic_tag_creation_contract(self):
        src=self.get("/app.js").text
        self.assertRegex(self.get("/").text, r'/app\.js\?v=\d+')
        self.assertIn('currentSignedActorId = person.id',src)
        self.assertIn('actor === currentSignedActorId',src)
        self.assertIn('currentCustomer?.employee_policy?.can_edit_customer !== false',src)
        self.assertIn('data-eedit=',src)
        self.assertIn('data-edelete=',src)
        self.assertIn('function openCommunicationMaintenance(e)',src)
        self.assertIn('/maintenance',src)
        self.assertIn('原始消息正文',src)
        self.assertIn('currentTimelineEvents.find(',src)
        self.assertIn('payload.batch = bid || null',src)
        self.assertIn('payload.intent = intent || null',src)
        single=src.split('async function submitEvent() {',1)[1].split(
            '/* ---------- 报价 ---------- */',1)[0]
        self.assertIn('await post(',single)
        self.assertNotIn('await patch(',single)
        owner_customer=self.get("/api/customers/CUS-IRIS").json()["customer"]
        other_customer=self.get("/api/customers/CUS-FAKE").json()["customer"]
        self.assertTrue(owner_customer["employee_policy"]["can_create_interaction"])
        self.assertTrue(owner_customer["employee_policy"]["can_create_opportunity"])
        self.assertFalse(other_customer["employee_policy"]["can_create_interaction"])

    def test_employee_ai_reply_tool_rich_details_only_from_owned_mailbox_and_customer(self):
        import json
        for account,owner in (("MAIL-TOOLS-OWN","usr_fake_iris"),
                               ("MAIL-TOOLS-OTHER","usr_alex")):
            self.conn.execute("""INSERT INTO channel_accounts(
                id,company_id,channel,address_normalized,verification_status,enabled)
                VALUES(?,'LANJING','email',?,'verified',1)""",
                (account,account.lower()+"@example.test"))
            self.conn.execute("""INSERT INTO user_channel_bindings(
                user_id,account_id,permission,is_default,active)
                VALUES(?,?,'owner',1,1)""",(owner,account))
        own_id="INB-TOOLS-OWN"
        samples=(
            (own_id,"CUS-IRIS","MAIL-TOOLS-OWN","Private owned reply",
             "Owned synthetic letter"),
            ("INB-TOOLS-CROSS","CUS-IRIS","MAIL-TOOLS-OTHER",
             "Different mailbox private reply","Foreign mailbox content"),
            ("INB-TOOLS-FOREIGN","CUS-FAKE","MAIL-TOOLS-OWN",
             "Different customer private reply","Foreign customer content"),
            ("INB-TOOLS-PENDING","CUS-IRIS","MAIL-TOOLS-OWN",
             "Pending synthetic reply","Pending full message content"),
        )
        for ix,(iid,cid,account,subject,body) in enumerate(samples,1):
            self.conn.execute("""INSERT INTO email_inbound(
                id,customer_id,mailbox_account_id,imap_folder,imap_uidvalidity,
                imap_uid,references_json,to_json,cc_json,attachments_json,
                kind,match_status,from_addr,subject,body_text,received_at_bj)
                VALUES(?,?,?,'INBOX','1',?,'[]','[]','[]','[]',
                       'reply','applied','synthetic@example.test',?,?,
                       '2026-11-04 09:00:00')""",
                (iid,cid,account,str(100+ix),subject,body))
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,mailbox_account_id,subject,status,approval_status)
            VALUES('EML-TOOLS-FOREIGN','CUS-IRIS','MAIL-TOOLS-OTHER',
                   'Different employee draft','awaiting_approval',
                   'awaiting_approval')""")
        for iid,cid,label in (
            (own_id,"CUS-IRIS","OWN"),
            ("INB-TOOLS-CROSS","CUS-IRIS","CROSS"),
            ("INB-TOOLS-FOREIGN","CUS-FAKE","FOREIGN"),
        ):
            self.conn.execute("""INSERT INTO email_reply_analysis(
                id,inbound_id,customer_id,provider,prompt_version,input_hash,
                status,summary,requested_products_json,risk_flags_json,
                requested_actions_json,reply_subject,reply_body,
                reply_outbox_id,analyzed_at)
                VALUES(?,?,?,'test','p1',?,'needs_review',?,
                       '["AO-168"]','["needs_quote_review"]',
                       '["send_sample"]','Synthetic suggested subject',
                       'Synthetic suggested draft',?,
                       '2026-11-04 10:00:00')""",
                ("AN-TOOLS-"+label,iid,cid,"hash-"+label,
                 "Summary "+label,
                 "EML-TOOLS-FOREIGN" if label=="OWN" else None))
        self.conn.execute("""INSERT INTO email_reply_analysis_revision(
            id,analysis_id,inbound_id,revision_no,feedback_text,
            previous_snapshot_json,created_by,created_at)
            VALUES('REV-TOOLS-OWN','AN-TOOLS-OWN','INB-TOOLS-OWN',2,
                   'Synthetic review by owner','{}','usr_fake_iris',
                   '2026-11-04 10:15:00')""")
        self.conn.commit()
        response=self.get("/api/email-ai/status?compact=1")
        self.assertEqual(response.status_code,200,response.text)
        report=response.json()
        self.assertEqual(len(report["recent"]),1)
        row=report["recent"][0]
        self.assertEqual(row["id"],"AN-TOOLS-OWN")
        self.assertEqual(row["inbound_subject"],"Private owned reply")
        self.assertEqual(row["reply_body"],"Synthetic suggested draft")
        self.assertEqual(row["requested_products"],["AO-168"])
        self.assertEqual(row["risk_flags"],["needs_quote_review"])
        self.assertEqual(row["requested_actions"],["send_sample"])
        self.assertEqual(row["revision_no"],2)
        self.assertEqual(row["human_feedback"],"Synthetic review by owner")
        self.assertIsNone(row["reply_outbox_id"])
        self.assertNotIn("provider_payload_json",str(row))
        self.assertEqual(len(report["pending"]),1)
        self.assertEqual(report["pending"][0]["inbound_id"],
                         "INB-TOOLS-PENDING")
        self.assertEqual(report["pending"][0]["body_text"],
                         "Pending full message content")
        self.assertNotIn("Different mailbox private reply",str(report))
        self.assertNotIn("Different customer private reply",str(report))
        self.assertTrue(report["action_capabilities"]["bulk_analyze"])
        self.assertTrue(report["action_capabilities"]["single_analyze"])
        self.assertTrue(report["action_capabilities"]["draft"])

    def _seed_personal_ai_tool_actions(self):
        for aid,uid,addr in (
            ("MAIL-REVIEW-OWN","usr_fake_iris","synthetic-iris@example.test"),
            ("MAIL-REVIEW-FOREIGN","usr_alex","synthetic-alex@example.test")):
            self.conn.execute("""INSERT INTO channel_accounts(
                id,company_id,channel,address_normalized,verification_status,enabled)
                VALUES(?,'LANJING','email',?,'verified',1)""",(aid,addr))
            self.conn.execute("""INSERT INTO user_channel_bindings(
                user_id,account_id,permission,is_default,active)
                VALUES(?,?,'owner',1,1)""",(uid,aid))
            self.conn.execute("""INSERT INTO email_account_signatures(
                account_id,signature_text,signature_html,show_logo,version,
                updated_by_user_id,updated_at)
                VALUES(?,'Regards, Synthetic Sales',
                   '<div>Regards, Synthetic Sales</div>',0,1,?,
                   '2026-11-04 09:00:00')""",(aid,uid))
        for label,cid,aid,review_uid in (
            ("IGN","CUS-IRIS","MAIL-REVIEW-OWN","usr_fake_iris"),
            ("BULK","CUS-IRIS","MAIL-REVIEW-OWN","usr_fake_iris"),
            ("OTHER-MAIL","CUS-IRIS","MAIL-REVIEW-FOREIGN","usr_fake_iris"),
            ("OTHER-CUSTOMER","CUS-FAKE","MAIL-REVIEW-OWN","usr_alex")):
            eid="EVT-REVIEW-"+label
            iid="INB-REVIEW-"+label
            self.conn.execute("""INSERT INTO events(id,customer_id,channel,
                direction,event_type,subject,body,occurred_at_bj)
                VALUES(?,?,'email','in','客户回复',?,
                'Fictional customer reply','2026-11-04 09:30:00')""",
                (eid,cid,"Synthetic inbound "+label))
            to_addr=("synthetic-alex@example.test"
                      if aid=="MAIL-REVIEW-FOREIGN" else
                      "synthetic-iris@example.test")
            self.conn.execute("""INSERT INTO email_inbound(
                id,event_id,customer_id,mailbox_account_id,kind,match_status,
                imap_folder,imap_uidvalidity,imap_uid,references_json,
                to_json,cc_json,attachments_json,body_truncated,
                from_addr,message_id,subject,body_text,received_at_bj,created_at)
                VALUES(?,?,?,?,'reply','applied','INBOX','1',?,'[]',?,
                '[]','[]',0,'buyer@example.test',?,?,
                'Synthetic unverified reply text',
                '2026-11-04 09:30:00','2026-11-04 09:31:00')""",
                (iid,eid,cid,aid,label,
                 __import__("json").dumps([to_addr]),
                 "<msg-"+label.lower()+"@example.test>",
                 "Re: Synthetic "+label))
            self.conn.execute("""INSERT INTO tasks(
                id,customer_id,event_id,action,note,kind,task_type,status,
                worker_state,is_send,assigned_user_id,created_at)
                VALUES(?,?,?,'Review fictional reply',
                '【客户新回复待处理】 synthetic','action','reply_review',
                'open','pending',0,?,'2026-11-04 09:32:00')""",
                ("TASK-REVIEW-"+label,cid,eid,review_uid))
        self.conn.commit()

    def test_provider_usage_uses_only_verified_personal_inbound_no_foreign_context(self):
        import json
        from datetime import datetime
        from zoneinfo import ZoneInfo
        self._seed_personal_ai_tool_actions()
        recent=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        for label,status,task in (
            ("IGN","completed","analyze_customer_reply_v1"),
            ("BULK","failed","analyze_customer_reply_v1"),
            ("OTHER-MAIL","completed","analyze_customer_reply_v1"),
            ("OTHER-CUSTOMER","completed","analyze_customer_reply_v1"),
            ("BULK","completed","generate_initial_outreach_v1"),
            ("IGN","completed","classify_inbound_inquiry_v1"),
            ("OTHER-MAIL","completed","classify_inbound_inquiry_v1"),
        ):
            self.conn.execute("""INSERT INTO provider_call_audit(
                id,task_name,prompt_version,provider_mode,status,
                customer_id,inbound_id,skill_routing_version,
                started_at,created_at)
                VALUES(?,?,'p1','fake',?,NULL,?,'test',?,?)""",
                ("PCA-PERSONAL-"+label+"-"+task,task,status,
                 "INB-REVIEW-"+label,recent,recent))
        for label,attribution in (
            ("VERIFIED",{"version":"m709-v1",
                "status":"backend_verified_at_invocation",
                "actor_user_id":"usr_fake_iris","inbound_id":"INB-REVIEW-IGN",
                "mailbox_account_id":"mail_iris_scope",
                "trigger":"authenticated_employee_reply"}),
            ("UNATTRIBUTED",{"version":"m709-v1",
                "status":"unattributed",
                "reason":"no_authenticated_execution_scope"}),
        ):
            self.conn.execute("""INSERT INTO provider_call_audit(
                id,task_name,prompt_version,provider_mode,status,
                inbound_id,skill_routing_version,jev_policy_json,
                started_at,created_at)
                VALUES(?,'analyze_customer_reply_v1','p1','fake',
                   'completed','INB-REVIEW-IGN','test',?,?,?)""",
                ("PCA-M709-"+label,
                 json.dumps({"_execution_attribution":attribution}),
                 recent,recent))
        self.conn.commit()
        iris=self.get("/api/email-ai/provider-efficiency?days=7&limit=12")
        self.assertEqual(iris.status_code,200,iris.text)
        data=iris.json()
        self.assertEqual(data["usage"]["calls"],4)
        self.assertEqual(data["usage"]["completed"],3)
        self.assertEqual(data["usage"]["failed"],1)
        self.assertEqual(data["usage"]["attributed_at_execution"],1)
        self.assertEqual(data["usage"]["legacy_current_scope"],3)
        self.assertFalse(data["token_counts_available"])
        self.assertEqual(set(data["usage"]["by_task"]),
                         {"analyze_customer_reply_v1",
                          "classify_inbound_inquiry_v1"})
        self.assertNotIn("buyer@example.test",str(data))
        self.assertNotIn("PCA-PERSONAL-OTHER",str(data))
        self.assertFalse(data["usage"]["sample_truncated"])
        alex=self.get("/api/email-ai/provider-efficiency?days=7&limit=12",
                      uid="usr_alex")
        self.assertEqual(alex.status_code,200,alex.text)
        self.assertEqual(alex.json()["usage"]["calls"],0)
        page=self.get("/app.js").text
        self.assertIn("本人入站询盘分类及回复分析调用",page)
        self.assertIn("执行时可信归因",page)
        self.assertIn("精确 Token 消耗",page)

    def test_personal_ai_bulk_only_calls_verified_owned_mail_and_ignore_is_idempotent(self):
        import multi_sales_original_reply_review_m702 as PERSONAL
        self._seed_personal_ai_tool_actions()
        # Ignoring cannot delete genuine email/timeline/task, and is bound to
        # the actual receiving mailbox AND customer owner.
        url="/api/email-inbound/INB-REVIEW-IGN/ignore-ai"
        foreign=self.send(url,{"reason":"not my mail"},uid="usr_alex")
        self.assertEqual(foreign.status_code,403,foreign.text)
        done=self.send(url,{"reason":"Human declined AI analysis"})
        self.assertEqual(done.status_code,200,done.text)
        self.assertEqual(done.json()["changed"],1)
        duplicate=self.send(url,{"reason":"duplicate click"})
        self.assertEqual(duplicate.status_code,200,duplicate.text)
        self.assertEqual(duplicate.json()["changed"],0)
        self.assertIsNotNone(self.conn.execute(
            "SELECT id FROM email_inbound WHERE id='INB-REVIEW-IGN'").fetchone())
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TASK-REVIEW-IGN'"
            ).fetchone()[0],"open")
        for iid in ("INB-REVIEW-OTHER-MAIL","INB-REVIEW-OTHER-CUSTOMER"):
            self.assertEqual(self.send("/api/email-inbound/"+iid+"/ignore-ai",
                            {"reason":"forged private email"}).status_code,403)
        self.assertIsNone(self.conn.execute(
            "SELECT ai_ignored_at FROM email_inbound WHERE id='INB-REVIEW-BULK'"
            ).fetchone()[0])
        # No actual model/network call: verify only one eligible inbound can
        # reach the existing personally scoped single-message AI service.
        with (patch.object(PERSONAL.PROVIDER,"provider_status",
                           return_value={"configured":True,"enabled":True}),
              patch.object(PERSONAL.REPLY_AI,"analyze_inbound",
                           return_value={"status":"needs_review",
                                         "created_draft":False,
                                         "reply_outbox_id":None}) as ai):
            bulk=self.send("/api/email-ai/analyze-pending",{})
        self.assertEqual(bulk.status_code,200,bulk.text)
        self.assertEqual(bulk.json()["checked"],1)
        self.assertEqual(bulk.json()["analyzed"],1)
        self.assertEqual(bulk.json()["needs_review"],1)
        self.assertEqual(bulk.json()["drafts_created"],0)
        self.assertFalse(bulk.json()["email_sent"])
        ai.assert_called_once()
        self.assertEqual(ai.call_args.args[1],"INB-REVIEW-BULK")
        self.assertEqual(ai.call_args.kwargs["actor"],"usr_fake_iris")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_personal_ai_revision_and_review_draft_fail_closed_on_unowned_or_approved(self):
        import multi_sales_original_reply_review_m702 as PERSONAL
        self._seed_personal_ai_tool_actions()
        self.conn.execute("""INSERT INTO email_reply_analysis(
            id,inbound_id,customer_id,provider,prompt_version,input_hash,
            status,summary,reply_subject,reply_body,requested_products_json,
            risk_flags_json)
            VALUES('AN-REVIEW-BULK','INB-REVIEW-BULK','CUS-IRIS',
            'mock','v1','hash','analyzed','Synthetic summary','Re: synthetic',
            'Synthetic draft content','[]','[]')""")
        self.conn.commit()
        for action,payload in (
            ("reanalyze",{"feedback":"This is fictional human context"}),
            ("analysis-draft",{}),
            ("manual-review-draft",{"reason":"Synthetic manual edit",
                                     "body_text":"Draft only, no send"})):
            with (patch.object(PERSONAL.PROVIDER,"provider_status",
                              return_value={"configured":True,"enabled":True}),
                  patch.object(PERSONAL.REPLY_AI,"reanalyze_inbound",
                               side_effect=AssertionError("Foreign model")) as rev,
                  patch.object(PERSONAL.REPLY_AI,"create_draft_from_current_analysis",
                               side_effect=AssertionError("Foreign draft")) as draft,
                  patch.object(PERSONAL.REPLY_AI,"create_manual_review_draft",
                               side_effect=AssertionError("Foreign draft")) as manual):
                response=self.send("/api/email-inbound/INB-REVIEW-OTHER-MAIL/"+
                                    action,payload)
                self.assertEqual(response.status_code,403,response.text)
                rev.assert_not_called()
                draft.assert_not_called()
                manual.assert_not_called()
        with (patch.object(PERSONAL.PROVIDER,"provider_status",
                           return_value={"configured":True,"enabled":True}),
              patch.object(PERSONAL.REPLY_AI,"reanalyze_inbound",
                           return_value={"status":"analyzed","revision_no":2,
                                         "reply_outbox_id":None}) as ai):
            revised=self.send("/api/email-inbound/INB-REVIEW-BULK/reanalyze",
                              {"feedback":"Use the customer's actual statement"})
        self.assertEqual(revised.status_code,200,revised.text)
        self.assertEqual(revised.json()["analysis"]["revision_no"],2)
        self.assertFalse(revised.json()["email_sent"])
        ai.assert_called_once()
        self.assertEqual(ai.call_args.kwargs["actor"],"usr_fake_iris")
        # Even when the global draft builder reports success, a wrong mailbox
        # cannot be committed. The transaction removes the forged outbox row.
        def counterfeit(conn,inbound_id,*,actor):
            conn.execute("""INSERT INTO email_outbox(
                id,customer_id,reply_to_inbound_id,mailbox_account_id,
                sales_owner_user_id,status,approval_status)
                VALUES('EML-WRONG-MAIL','CUS-IRIS',?,
                'MAIL-REVIEW-FOREIGN','usr_alex','awaiting_approval',
                'awaiting_approval')""",(inbound_id,))
            return {"status":"analyzed","created_draft":True,
                    "reply_outbox_id":"EML-WRONG-MAIL"}
        with patch.object(PERSONAL.REPLY_AI,
            "create_draft_from_current_analysis",side_effect=counterfeit):
            blocked=self.send("/api/email-inbound/INB-REVIEW-BULK/analysis-draft",{})
        self.assertEqual(blocked.status_code,409,blocked.text)
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM email_outbox WHERE id='EML-WRONG-MAIL'").fetchone())
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,reply_to_inbound_id,mailbox_account_id,
            sales_owner_user_id,status,approval_status,approved_at,
            email_mcp_msgid)
            VALUES('EML-ALREADY-APPROVED','CUS-IRIS','INB-REVIEW-BULK',
            'MAIL-REVIEW-OWN','usr_fake_iris','scheduled','approved',
            '2026-11-04 09:59:00','broker-should-not-touch')""")
        self.conn.execute("""UPDATE email_reply_analysis
            SET reply_outbox_id='EML-ALREADY-APPROVED'
            WHERE id='AN-REVIEW-BULK'""")
        self.conn.commit()
        with (patch.object(PERSONAL.PROVIDER,"provider_status",
                           return_value={"configured":True,"enabled":True}),
              patch.object(PERSONAL.REPLY_AI,"reanalyze_inbound",
                           side_effect=AssertionError("Must not call")) as ai):
            refused=self.send("/api/email-inbound/INB-REVIEW-BULK/reanalyze",
                              {"feedback":"Try to mutate scheduled email"})
            self.assertEqual(refused.status_code,409,refused.text)
            ai.assert_not_called()
        scheduled=self.conn.execute(
            "SELECT status,email_mcp_msgid FROM email_outbox WHERE id='EML-ALREADY-APPROVED'"
            ).fetchone()
        self.assertEqual(tuple(scheduled),("scheduled","broker-should-not-touch"))

    def test_original_ui_email_monitor_uses_signed_mailbox_headers_only(self):
        source=self.get("/app.js").text
        self.assertRegex(self.get("/").text, r'/app\.js\?v=\d+')
        self.assertIn('function mailboxOwnHeadersHtml(result)',source)
        self.assertIn('status?.scope === "signed_employee_mailbox_only"',source)
        self.assertIn('/api/employee-workspace/channels/email/inbox-preview?limit=20',source)
        self.assertIn('bindMailboxPreview("bounces",r)',source)
        self.assertIn('bindMailboxPreview("replies",r)',source)
        self.assertIn('const capabilities = r.action_capabilities || {}',source)
        self.assertIn('capabilities.bulk_analyze !== false',source)
        self.assertIn('capabilities.draft !== false',source)

    def test_m638_own_manual_tasks_visible_but_foreign_private_task_note_hidden(self):
        for tid,cid,assignee,note in (("TSK-FOREIGN","CUS-FAKE","usr_alex",
                                         "Private sales task: client email secret"),
                                        ("TSK-OWN","CUS-IRIS","usr_fake_iris",
                                         "Document compliance review")):
            self.conn.execute("""INSERT INTO tasks(id,customer_id,action,note,status,
                   assigned_user_id,is_send,worker_state)
                   VALUES(?,?,?,?,'open',?,0,'manual_only')""",
                (tid,cid,"Synthetic task",note,assignee))
        self.conn.commit()
        other=self.get("/api/customers/CUS-FAKE/timeline").json()
        self.assertEqual(other["tasks"],[])
        self.assertNotIn("email secret",str(other))
        own=self.get("/api/customers/CUS-IRIS/timeline").json()
        self.assertEqual([t["id"] for t in own["tasks"]],["TSK-OWN"])

    def send(self,path,payload,uid="usr_fake_iris"):
        import json
        raw=json.dumps(payload).encode("utf-8")
        headers=AUTH.make_headers("POST",path,raw,uid,SIGNING_KEY)
        return self.client.post(path,content=raw,headers={**headers,
                                                         "Content-Type":"application/json"})

    def test_exact_original_contact_and_quote_form_authorized_for_my_customer(self):
        path="/api/customers/CUS-IRIS/contacts"
        contact=self.send(path,{"name":"Fictional Buyer","email":"buyer@example.test",
            "role":"Procurement","level":"B","notes":"Test notes",
            "is_do_not_send":1,"is_primary":1})
        self.assertEqual(contact.status_code,200,contact.text)
        con=self.conn.execute("""SELECT customer_id,name,is_do_not_send,is_primary
            FROM contacts WHERE id=?""",(contact.json()["id"],)).fetchone()
        self.assertEqual(tuple(con),("CUS-IRIS","Fictional Buyer",1,1))
        quote=self.send("/api/customers/CUS-IRIS/quotes",{
            "product_code":"AO-168","product_name":None,"price":4.5,"currency":"USD",
            "unit":"kg","incoterm":"FOB","qty":"2000kg","moq":"500kg",
            "packing":"25kg bags","destination":"Testport",
            "valid_until":"2026-11-30","note":"Test quote","opportunity_id":None})
        self.assertEqual(quote.status_code,200,quote.text)
        row=self.conn.execute("""SELECT customer_id,product_code,unit,moq,packing,
            destination FROM quotes WHERE id=?""",(quote.json()["id"],)).fetchone()
        self.assertEqual(tuple(row),("CUS-IRIS","AO-168","kg","500kg",
                                     "25kg bags","Testport"))
        self.assertFalse(quote.json()["email_sent"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_other_salespersons_customer_cannot_be_edited_from_original_form(self):
        for endpoint,data in (("contacts",{"name":"Unapproved"}),
                              ("quotes",{"product_code":"AO-168","price":2.0})):
            result=self.send("/api/customers/CUS-FAKE/"+endpoint,data)
            self.assertEqual(result.status_code,403,(endpoint,result.text))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM contacts").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM quotes").fetchone()[0],0)

    def test_shared_profile_editor_same_contract_admin_and_sales_owner(self):
        # Exactly the original CRM profile dialog request, using the same
        # ProfileIn / profile write service for the signed employee route.
        # The admin must not be denied solely by the string 'admin'; both
        # roles are still limited to the customer they actually own.
        import json
        def put(uid,cid,data):
            path=f"/api/customers/{cid}/profile"
            raw=json.dumps(data,ensure_ascii=False).encode()
            head=AUTH.make_headers("PUT",path,raw,uid,SIGNING_KEY)
            return self.client.put(path,content=raw,headers={
                **head,"Content-Type":"application/json"})
        sales_read=self.get("/api/customers/CUS-IRIS/profile").json()
        self.assertEqual(sales_read["markdown"],"")
        self.assertEqual(sales_read["name"],"Synthetic Iris Customer")
        self.assertEqual(self.get("/api/customers/CUS-FAKE/profile").status_code,200)
        blocked=put("usr_fake_iris","CUS-FAKE",{
            "markdown":"Attempted change","mode":"replace"})
        self.assertEqual(blocked.status_code,403,blocked.text)
        self.assertEqual(self.conn.execute(
            "SELECT COALESCE(profile_md,'') FROM customers WHERE id='CUS-FAKE'"
            ).fetchone()[0],"")
        first=put("usr_fake_iris","CUS-IRIS",{
            "markdown":"# Confirmed synthetic facts","mode":"append",
            "heading":"2026-11-04 Research","reason":"Fixture staff append"})
        self.assertEqual(first.status_code,200,first.text)
        self.assertTrue(first.json()["changed"])
        self.assertEqual(first.json()["before_len"],0)
        again=put("usr_fake_iris","CUS-IRIS",{
            "markdown":"Additional sample assessment","mode":"append",
            "heading":"Review checkpoint"})
        self.assertEqual(again.status_code,200,again.text)
        profile=self.get("/api/customers/CUS-IRIS/profile").json()
        self.assertIn("# Confirmed synthetic facts",profile["markdown"])
        self.assertIn("## Review checkpoint",profile["markdown"])
        self.assertIn("Additional sample assessment",profile["markdown"])
        self.assertEqual(profile["length"],again.json()["after_len"])
        replaced=put("usr_fake_iris","CUS-IRIS",{
            "markdown":"# Replacement synthetic record","mode":"replace",
            "reason":"Verified replacement"})
        self.assertEqual(replaced.status_code,200,replaced.text)
        self.assertEqual(self.get("/api/customers/CUS-IRIS/profile")
                         .json()["markdown"],"# Replacement synthetic record")
        twice=put("usr_fake_iris","CUS-IRIS",{
            "markdown":"# Replacement synthetic record","mode":"replace"})
        self.assertEqual(twice.status_code,200,twice.text)
        self.assertFalse(twice.json()["changed"])
        # Owner-bound administrator gets the SAME normal edit ability, but
        # not universal editing of another employee's customer.
        owner_admin=put("usr_alex","CUS-FAKE",{
            "markdown":"# Admin's own customer","mode":"replace"})
        self.assertEqual(owner_admin.status_code,200,owner_admin.text)
        denied_admin=put("usr_alex","CUS-IRIS",{
            "markdown":"Cross-owner privilege","mode":"replace"})
        self.assertEqual(denied_admin.status_code,403,denied_admin.text)
        self.assertIn("Replacement synthetic",self.get(
            "/api/customers/CUS-IRIS/profile",uid="usr_alex").json()["markdown"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertGreater(self.conn.execute("""SELECT COUNT(*) FROM change_log
            WHERE entity='customers' AND field='profile_md'
              AND actor='usr_fake_iris'""").fetchone()[0],1)
        invalid=put("usr_fake_iris","CUS-IRIS",{
            "markdown":"Invalid mode should never write","mode":"something_else"})
        self.assertEqual(invalid.status_code,400,invalid.text)
        self.assertEqual(self.get("/api/customers/CUS-IRIS/profile")
                         .json()["markdown"],"# Replacement synthetic record")

    def test_profile_shared_service_auto_status_transition_matches_original(self):
        import json
        path="/api/customers/CUS-IRIS/profile"
        self.conn.execute("""UPDATE customers SET status='背调中'
            WHERE id='CUS-IRIS'""")
        self.conn.commit()
        raw=json.dumps({"markdown":"Synthetic complete research",
                        "mode":"append"}).encode()
        headers=AUTH.make_headers("PUT",path,raw,"usr_fake_iris",SIGNING_KEY)
        result=self.client.put(path,content=raw,headers={
            **headers,"Content-Type":"application/json"})
        self.assertEqual(result.status_code,200,result.text)
        row=self.conn.execute(
            "SELECT status,profile_md FROM customers WHERE id='CUS-IRIS'"
            ).fetchone()
        self.assertEqual(row["status"],"背调完成，待发送确认")
        self.assertEqual(row["profile_md"],"Synthetic complete research")
        # No automatic new outreach/approval is produced by saving research.
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_admin_role_normal_sales_operations_still_require_exact_customer_owner(self):
        # Admin does not lose ordinary owned-customer sales functions, and
        # admin role alone cannot silently overwrite another employee's
        # records.  One role policy, not username-specific exceptions.
        own=self.send("/api/customers/CUS-FAKE/contacts",{
            "name":"Synthetic Admin-Owned Contact",
            "email":"admin-own-buyer@example.test",
            "role":"Procurement"},uid="usr_alex")
        self.assertEqual(own.status_code,200,own.text)
        denied=self.send("/api/customers/CUS-IRIS/contacts",{
            "name":"Cross-owner attempt",
            "email":"other-buyer@example.test"},uid="usr_alex")
        self.assertEqual(denied.status_code,403,denied.text)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM contacts").fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT customer_id FROM contacts WHERE id=?",
            (own.json()["id"],)).fetchone()[0],"CUS-FAKE")

    def test_shared_quick_customer_intake_uses_authenticated_creator_not_role_exception(self):
        # Admin and sales may create their own fictional customers through
        # the very same intake service; neither may select another owner or
        # generate outreach/approval as a side effect.
        for uid,tag in (("usr_alex","admin"),("usr_fake_iris","sales")):
            response=self.send("/api/intake/quick",{
                "company_name":f"Fictional {tag} Materials Buyer",
                "website":f"https://{tag}-intake.example.test",
                "country":"Fictionland",
                "notes":"Created in test-only database"},
                uid=uid)
            self.assertEqual(response.status_code,200,response.text)
            self.assertTrue(response.json().get("customer_id"),response.text)
            row=self.conn.execute("""SELECT owner_user_id,excluded
                FROM customers WHERE id=?""",
                (response.json()["customer_id"],)).fetchone()
            self.assertEqual(row["owner_user_id"],uid)
            self.assertEqual(row["excluded"],1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_original_legacy_profile_controller_reuses_same_profile_service(self):
        # Original admin API and employee signed API must not implement two
        # unrelated markdown append/replace semantics. Check the preexisting
        # original router's own entrypoint against the same fake SQLite.
        import router_write as LEGACY
        import customer_profile_shared_service as PROFILE
        self.assertIs(LEGACY.ProfileIn,PROFILE.ProfileIn)
        def connect():
            c=sqlite3.connect(self.path)
            c.row_factory=sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            return c
        with patch.object(LEGACY,"get_conn",side_effect=connect):
            response=LEGACY.put_profile("CUS-FAKE",LEGACY.ProfileIn(
                markdown="Legacy synthetic company facts",mode="append",
                heading="Old UI review",reason="Original shared profile"))
            self.assertEqual(response["mode"],"append")
            self.assertTrue(response["changed"])
            state=LEGACY.get_profile("CUS-FAKE")
            self.assertEqual(state["markdown"],"Legacy synthetic company facts")
        self.assertEqual(self.get("/api/customers/CUS-FAKE/profile")
                         .json()["markdown"],"Legacy synthetic company facts")
        self.assertEqual(self.conn.execute("""SELECT actor FROM change_log
            WHERE entity='customers' AND entity_id='CUS-FAKE'
              AND field='profile_md' ORDER BY id DESC LIMIT 1"""
                         ).fetchone()[0],"web")

    def test_unmigrated_original_features_still_fail_closed(self):
        self.assertEqual(self.client.get("/original-crm-preview").status_code,401)
        self.assertEqual(self.client.get("/app.js").status_code,401)
        self.assertEqual(self.client.get("/api/customers").status_code,401)
        self.assertEqual(self.get("/api/email-approvals").status_code,200)
        self.assertEqual(self.get("/api/email-approvals").json()["items"],[])
        self.assertEqual(self.get("/api/whatsapp-approvals").status_code,200)
        self.assertEqual(self.get("/api/whatsapp-approvals").json()["items"],[])
        self.assertEqual(self.get("/api/orchestrator/run-once").status_code,404)
        self.assertEqual(self.get("/api/customers?excluded=banana").status_code,422)
        post=AUTH.make_headers("POST","/api/email-outbox/FAKE/send-now",b"{}",
                               "usr_fake_iris",SIGNING_KEY)
        self.assertEqual(self.client.post("/api/email-outbox/FAKE/send-now",
                        headers=post,content=b"{}").status_code,405)

    def test_original_today_prospect_and_notifications_use_same_api_paths(self):
        for path in ("/api/workbench?compact=1&summary=1",
                     "/api/agent-work/queue?limit=12&compact=1",
                     "/api/task-work/overview?limit=8",
                     "/api/notifications?limit=150",
                     "/api/prospects?limit=200&summary_only=1",
                     "/api/discovery/products?compact=1",
                     "/api/discovery/countries"):
            resp=self.get(path)
            self.assertEqual(resp.status_code,200,(path,resp.text[:300]))
        work=self.get("/api/workbench?compact=1").json()
        self.assertEqual(work["counts"]["reply_pending"],0)
        self.assertEqual(work["overdue"],[])
        self.assertFalse(work["wa"]["independent_channel_ready"])
        self.assertFalse(self.get("/api/whatsapp-approvals").json()["channel_ready"])
        self.assertEqual(self.get("/api/notifications").json()["items"],[])
        self.assertEqual(self.get("/api/prospects").json()["items"],[])

    def test_original_board_and_search_share_company_but_hide_other_mailboxes(self):
        board=self.get("/api/board?limit_per_col=40")
        self.assertEqual(board.status_code,200,board.text[:300])
        rows=[x for col in board.json()["columns"] for x in col["items"]]
        self.assertEqual({x["id"] for x in rows},{"CUS-FAKE","CUS-IRIS"})
        private_search=self.get("/api/search?q=private")
        self.assertEqual(private_search.status_code,200,private_search.text[:250])
        self.assertEqual(private_search.json()["items"],[])
        self.conn.execute("""INSERT INTO events(id,customer_id,channel,direction,
             subject,body) VALUES('EVT-FAKE-SHARED','CUS-IRIS','phone','in',
             'business conversation','Client said <img src=x onerror=alert(1)>')""")
        self.conn.commit()
        shared=self.get("/api/search?q=business")
        self.assertEqual(shared.status_code,200,shared.text[:300])
        self.assertEqual(len(shared.json()["items"]),1)
        self.assertIn("&lt;img",shared.json()["items"][0]["snip"])
        self.assertNotIn("<img",shared.json()["items"][0]["snip"])

    def test_canonical_visual_assets_use_exact_original_files(self):
        for url,file in (("/knowledge.css","knowledge.css"),
                         ("/favicon.svg","favicon.svg"),
                         ("/icon-192.png","icon-192.png"),
                         ("/manifest.webmanifest","manifest.webmanifest")):
            response=self.get(url)
            self.assertEqual(response.status_code,200,url)
            self.assertEqual(response.content,(ORIGINAL.WEB/file).read_bytes())
            self.assertEqual(self.client.get(url).status_code,401)

    def test_m636_original_navigation_shell_uses_signed_employee_not_alex_runtime(self):
        for endpoint,expected_keys in (
            ("/api/runtime-control",("workspace","automation_enabled")),
            ("/api/ui-pulse",("approvals","notifications_unread")),
            ("/api/attention-center?limit=200",("items","counts")),
            ("/api/whatsapp-inbound?limit=200",("items","channel_ready")),
            ("/api/agent-daily-activity?limit=30",("counts","recent_runs")),
            ("/api/access",("urls","authentication_required"))):
            result=self.get(endpoint)
            self.assertEqual(result.status_code,200,(endpoint,result.text[:450]))
            for key in expected_keys:self.assertIn(key,result.json())
            self.assertEqual(self.client.get(endpoint).status_code,401)
        runtime=self.get("/api/runtime-control").json()
        self.assertTrue(runtime["workspace"]["safe_mode"])
        self.assertFalse(runtime["automation_enabled"])
        self.assertFalse(self.get("/api/whatsapp-inbound").json()["channel_ready"])
        self.assertEqual(self.get("/api/ui-pulse").json()["approvals"]["count"],0)

    def test_m636_all_original_tab_read_routes_return_exact_render_contracts(self):
        endpoints=("/api/dossier?product=AO-168",
            "/api/gaps","/api/gaps?field=country",
            "/api/duplicates?min_score=0.72",
            "/api/products/check?codes=AO-168,Unknown-999",
            "/api/imports","/api/email-bounces/status",
            "/api/email-replies/status","/api/email-followups/status",
            "/api/email-ai/status?compact=1","/api/intake/overview",
            "/api/email-accounts/mine")
        for endpoint in endpoints:
            result=self.get(endpoint)
            self.assertEqual(result.status_code,200,(endpoint,result.text[:450]))
        self.assertFalse(self.get("/api/gaps?field=country").json()["bulk_enabled"])
        self.assertFalse(self.get("/api/duplicates").json()["merge_enabled"])
        self.assertEqual(self.get("/api/email-accounts/mine").json()["accounts"],[])
        self.assertFalse(self.get("/api/email-bounces/status").json()["sync_available"])
        self.assertFalse(self.get("/api/email-replies/status").json()["sync_available"])
        # Current unified employee policy allows ordinary staff to issue
        # their own integration tokens; no Iris-specific restriction.
        self.assertTrue(self.get("/api/intake/overview").json()["can_issue_token"])

    def test_stage2_followup_status_shows_own_blocked_and_due_without_private_alex(self):
        from datetime import datetime,timedelta
        due=(datetime.now()-timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        for tid,cid,assignee in (
            ("TSK-IRIS-FUP","CUS-IRIS","usr_fake_iris"),
            ("TSK-ALEX-FUP","CUS-FAKE","usr_alex"),
        ):
            self.conn.execute("""INSERT INTO tasks(id,customer_id,kind,status,
                action,due_date,is_send,assigned_user_id,task_type)
                VALUES(?,?,'follow_up','open','Synthetic Email followup',?,1,?,'no_reply_followup')""",
                (tid,cid,due,assignee))
        for gid,tid,cid in (
            ("FUP-IRIS","TSK-IRIS-FUP","CUS-IRIS"),
            ("FUP-ALEX","TSK-ALEX-FUP","CUS-FAKE"),
        ):
            self.conn.execute("""INSERT INTO email_followup_generation(
                id,task_id,customer_id,provider,prompt_version,input_hash,
                status,block_reason)
                VALUES(?,?,?,'fake','v1','fixture-hash','blocked','synthetic_review_required')""",
                (gid,tid,cid))
        self.conn.commit()
        from unittest.mock import patch
        with patch.object(LIVE.ORIGINAL_TOOL_API.AI_PROVIDER,"provider_status",
                          return_value={"configured":True,"enabled":True,"mode":"fake",
                                        "model":"synthetic-model","secret_key":"DO_NOT_RETURN"}):
            iris=self.get("/api/email-followups/status").json()
            alex=self.get("/api/email-followups/status",uid="usr_alex").json()
        self.assertEqual([x["id"] for x in iris["recent"]],["FUP-IRIS"])
        self.assertEqual([x["id"] for x in alex["recent"]],["FUP-ALEX"])
        self.assertEqual([x["task_id"] for x in iris["candidates"]],["TSK-IRIS-FUP"])
        self.assertEqual([x["task_id"] for x in alex["candidates"]],["TSK-ALEX-FUP"])
        self.assertTrue(iris["provider"]["configured"])
        self.assertNotIn("DO_NOT_RETURN",str(iris))
        self.assertEqual(iris["counts"]["blocked"],1)
        self.assertEqual(iris["scope"],"signed_employee_owned_tasks_and_mailboxes")

    def test_stage2_employee_can_generate_only_his_or_her_own_followup(self):
        for tid,cid,assignee in (
            ("TSK-IRIS-FUP","CUS-IRIS","usr_fake_iris"),
            ("TSK-ALEX-FUP","CUS-FAKE","usr_alex"),
        ):
            self.conn.execute("""INSERT INTO tasks(
                id,customer_id,kind,status,action,is_send,assigned_user_id)
                VALUES(?,?,'follow_up','open','Synthetic email task',1,?)""",
                (tid,cid,assignee))
        self.conn.commit()
        seen=[]
        def synthetic_generation(conn,task_id,**kwargs):
            # The employee endpoint must not acquire an immediate write lock
            # throughout slow AI generation: unrelated CRM writes still work.
            with sqlite3.connect(self.path,timeout=0.2) as independent:
                independent.execute("BEGIN IMMEDIATE")
                independent.rollback()
            seen.append((task_id,kwargs))
            return {"id":"FUP-MOCK","status":"generated","created_draft":False}
        with patch.object(LIVE.FOLLOWUP_SERVICE,"generate_for_task",
                          side_effect=synthetic_generation):
            own=self.send("/api/tasks/TSK-IRIS-FUP/generate-followup",
                          {"create_draft":True})
            foreign=self.send("/api/tasks/TSK-ALEX-FUP/generate-followup",
                              {"create_draft":True})
            own_alex=self.send("/api/tasks/TSK-ALEX-FUP/generate-followup",
                               {"create_draft":True},uid="usr_alex")
        self.assertEqual(own.status_code,200,own.text[:300])
        self.assertEqual(foreign.status_code,403,foreign.text[:300])
        self.assertEqual(own_alex.status_code,200,own_alex.text[:300])
        self.assertEqual([x[0] for x in seen],["TSK-IRIS-FUP","TSK-ALEX-FUP"])
        self.assertEqual([x[1]["expected_owner_user_id"] for x in seen],
                         ["usr_fake_iris","usr_alex"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_stage2_due_bulk_uses_signed_owner_and_test_database(self):
        seen=[]
        def generated(**kwargs):
            with kwargs["conn_factory"]() as conn:
                count=conn.execute("SELECT count(*) FROM customers").fetchone()[0]
            seen.append((kwargs["owner_user_id"],count))
            return {"ok":True,"checked":0,"generated":0,"drafts_created":0,
                    "blocked":0,"needs_review":0,"failed":0}
        with patch.object(LIVE.FOLLOWUP_SYNC,"generate_due",side_effect=generated):
            iris=self.send("/api/email-followups/generate-due",{})
            alex=self.send("/api/email-followups/generate-due",{},uid="usr_alex")
        self.assertEqual(iris.status_code,200,iris.text[:300])
        self.assertEqual(alex.status_code,200,alex.text[:300])
        self.assertEqual(seen,[("usr_fake_iris",2),("usr_alex",2)])

    def test_m637_four_remaining_tool_reads_respect_administrator_boundaries(self):
        endpoints=("/api/lanjing/country-admission/preview",
            "/api/email-ai/provider-settings",
            "/api/email-ai/provider-efficiency?days=1&limit=12",
            "/api/p1-history?source_kind=email",
            "/api/backups", "/api/workspaces")
        for path in endpoints:
            response=self.get(path)
            self.assertEqual(response.status_code,200,(path,response.text[:350]))
            self.assertEqual(self.client.get(path).status_code,401)
        country=self.get(endpoints[0]).json()
        self.assertFalse(country["can_apply"])
        self.assertFalse(self.get(endpoints[1]).json()["can_edit"])
        self.assertFalse(self.get(endpoints[4]).json()["can_backup"])
        self.assertNotIn("secret",self.get(endpoints[1]).text.lower())
        self.assertNotIn(str(self.path.parent),self.get(endpoints[4]).text)
        for path in ("/api/lanjing/country-admission/apply",
                     "/api/backups", "/api/email-ai/provider-settings"):
            response=self.send(path,{"confirmed":True,"enabled":True})
            self.assertEqual(response.status_code,405,(path,response.text[:300]))

    def test_m637_historical_knowledge_never_exposes_former_email_messages(self):
        mock_search={"matches":[{"legacy_customer_id":"CUS-1001",
            "name":"Example Legacy Polymer","domain":"legacy.example.test",
            "country":"Syntheticland","legacy_status_only":"private commercial stage"}],
            "total_matches":1}
        mock_detail={"company":{"legacy_customer_id":"CUS-1001",
            "name":"Example Legacy Polymer","domain":"legacy.example.test",
            "country":"Syntheticland","customer_type":"Polymer"},
            "historical_only":{"excluded":False},
            "contacts":[{"name":"Old contact","business_email":"private@legacy.example.test"}],
            "evidence":[{"summary":"PRIVATE EMAIL CONTENT FROM ALEX"}],
            "restrictions":[{"severity":"hard_block","category":"do_not_send",
                             "reason":"PRIVATE EMAIL CONTENT FROM ALEX"}]}
        with patch.object(LIVE.ORIGINAL_RESTRICTED.KB,"search_companies",return_value=mock_search),\
             patch.object(LIVE.ORIGINAL_RESTRICTED.KB,"history",return_value=mock_detail):
            listing=self.get("/api/workspaces/knowledge/search?q=polymer")
            self.assertEqual(listing.status_code,200,listing.text)
            self.assertEqual(listing.json()["items"][0]["company_name"],"Example Legacy Polymer")
            self.assertNotIn("private commercial stage",listing.text)
            entry=self.get("/api/workspaces/knowledge/customers/CUS-1001")
            self.assertEqual(entry.status_code,200,entry.text)
            for forbidden in ("private@legacy.example.test","Old contact",
                              "PRIVATE EMAIL CONTENT FROM ALEX"):
                self.assertNotIn(forbidden,entry.text)
            self.assertEqual(entry.json()["historical_contacts"],[])
            self.assertEqual(entry.json()["historical_evidence"],[])


if __name__=="__main__":unittest.main()
