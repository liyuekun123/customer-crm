"""Private email review queues are employee-owned; customer timelines stay shared."""
from __future__ import annotations

import datetime
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from starlette.requests import Request

import db
import router_email as RE
import router_whatsapp as RW
import app as APP
import multi_sales_identity as IDENTITY
import multi_sales_team_timeline_m686 as TEAM_TIMELINE
import multi_sales_original_detail_m638 as ORIGINAL_DETAIL
import multi_sales_original_views_m631 as ORIGINAL_VIEWS
import email_engagement_service as ENG
import services as SV
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient


IRIS = "usr_iris_scope_test"


def signed_request(user_id: str | None):
    request = Request({
        "type": "http", "method": "GET", "path": "/api/email-approvals",
        "headers": [], "query_string": b"",
    })
    if user_id:
        request.state.crm_user_id = user_id
    return request


class EmailApprovalEmployeeScopeTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="email-approval-owner-", suffix=".db")
        os.close(fd)
        conn = db.get_conn(self.path)
        db.init_db(conn)
        now = datetime.datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("""INSERT OR IGNORE INTO crm_users(
            id,username,display_name,role,status)
            VALUES(?, 'alexli', 'Alex', 'admin', 'active')""",
            (IDENTITY.ALEX_ID,))
        conn.execute("""INSERT INTO crm_users(
            id,username,display_name,role,status)
            VALUES(?, 'iris@example.test', 'Iris', 'sales', 'active')""",
            (IRIS,))
        conn.execute("""INSERT INTO customers(id,name,status,created_at,updated_at,owner_user_id)
            VALUES('CUS-ALEX','Alex Customer','准备',?,?,?)""",
            (now,now,IDENTITY.ALEX_ID))
        conn.execute("""INSERT INTO customers(id,name,status,created_at,updated_at,owner_user_id)
            VALUES('CUS-IRIS','Iris Customer','准备',?,?,?)""",
            (now,now,IRIS))
        conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail-iris','LANJING','email','iris@example.test','verified',0)""")
        conn.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,is_default,active)
            VALUES(?,'mail-iris','owner',1,1)""",(IRIS,))
        rows = (
            ("EML-ALEX-PENDING","CUS-ALEX","awaiting_approval",IDENTITY.ALEX_ID,None,None),
            ("EML-LEGACY-PENDING","CUS-ALEX","awaiting_approval",None,None,None),
            ("EML-IRIS-PENDING","CUS-IRIS","awaiting_approval",IRIS,"mail-iris",None),
            ("EML-ALEX-SENT","CUS-ALEX","sent",IDENTITY.ALEX_ID,None,now),
            ("EML-LEGACY-SENT","CUS-ALEX","sent",None,None,now),
            ("EML-IRIS-SENT","CUS-IRIS","sent",IRIS,"mail-iris",now),
        )
        for email_id,cid,status,owner,mailbox,sent_at in rows:
            conn.execute("""INSERT INTO email_outbox(
                id,customer_id,status,approval_status,sales_owner_user_id,
                mailbox_account_id,subject,body_text,created_at,updated_at,sent_at)
                VALUES(?,?,?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (email_id,cid,status,
                 "approved" if status=="sent" else "awaiting_approval",
                 owner,mailbox,"Synthetic "+email_id,"Synthetic body",
                 now,now,sent_at))
        conn.commit()
        conn.close()
        self.alex = signed_request(IDENTITY.ALEX_ID)
        self.iris = signed_request(IRIS)

    def tearDown(self):
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _open(self):
        return db.get_conn(self.path)

    def test_real_alex_legacy_http_approvals_exposes_parallel_progress(self):
        """The signed Alex browser uses router_email, NOT personal views.

        A previous UI fix populated only the personal adapter's JSON, so
        Alex still saw '采购联系人并行开发 · 0 项' after a successful request.
        Test the real /api/email-approvals HTTP route and preserve scope.
        """
        import lanjing_manual_info_followup as HANDOFF
        with self._open() as conn:
            HANDOFF.ensure_schema(conn)
            for eid,cid,owner,addr in (
                    ("EML-ALEX-PENDING","CUS-ALEX",IDENTITY.ALEX_ID,
                     "info@alex.example.test"),
                    ("EML-ALEX-SENT","CUS-ALEX",IDENTITY.ALEX_ID,
                     "info@alex.example.test"),
                    ("EML-IRIS-PENDING","CUS-IRIS",IRIS,
                     "info@iris.example.test")):
                conn.execute(
                    """INSERT INTO lanjing_manual_info_followup_requests(
                       email_id,customer_id,requested_by,original_recipient,
                       requested_at,deadline_date,mode,max_contacts,state,updated_at)
                       VALUES(?,?,?,?,?,'2026-12-01','parallel',3,
                              'research',?)""",
                    (eid,cid,owner,addr,"2026-11-26 11:04:33",
                     "2026-11-26 11:04:33"))
            conn.commit()
        app_for_test=FastAPI()
        @app_for_test.middleware("http")
        async def synthetic_signed_user(request,call_next):
            request.state.crm_user_id=(
                IRIS if request.headers.get("x-fixture-owner")=="iris"
                else IDENTITY.ALEX_ID)
            return await call_next(request)
        app_for_test.include_router(RE.router)
        with (patch.object(RE,"get_conn",side_effect=self._open),
              TestClient(app_for_test) as client):
            alex=client.get("/api/email-approvals?sent_history_limit=0")
            iris=client.get("/api/email-approvals?sent_history_limit=0",
                            headers={"x-fixture-owner":"iris"})
        self.assertEqual(alex.status_code,200,alex.text[:500])
        self.assertEqual(iris.status_code,200,iris.text[:500])
        a=alex.json();i=iris.json()
        self.assertEqual(
            {x["id"] for x in a["parallel_research"]},
            {"EML-ALEX-PENDING","EML-ALEX-SENT"})
        self.assertEqual(
            {x["id"] for x in i["parallel_research"]},
            {"EML-IRIS-PENDING"})
        item=next(x for x in a["items"]
                  if x["id"]=="EML-ALEX-PENDING")
        self.assertEqual(item["manual_info_handoff"]["mode"],"parallel")
        self.assertEqual(item["manual_info_handoff"]["max_contacts"],3)
        self.assertEqual(item["manual_info_handoff"]["state"],"research")
        self.assertFalse(any(x["id"]=="EML-ALEX-SENT" for x in a["items"]))
        self.assertTrue(any(x["id"]=="EML-ALEX-SENT"
                            for x in a["parallel_research"]))
        self.assertFalse(any(x["id"]=="EML-IRIS-PENDING"
                             for x in a["parallel_research"]))

    def test_existing_alex_review_overlay_propagates_verified_parent_flag(self):
        # The production 4180 endpoint is router_email, not the standalone
        # PERSONAL_VIEWS endpoint. The overlay must carry its newly proven
        # review state AND use it for the visible attention count.
        with self._open() as c:
            c.execute("""UPDATE email_outbox SET needs_attention=1
                WHERE id='EML-IRIS-PENDING'""")
        projection={'items':[{'id':'EML-IRIS-PENDING',
                              'mailbox_account_id':'mail-iris',
                              'outbound_parent_verified':True,
                              'legacy_parent_attention_resolved':True,
                              'needs_attention_display':False}]}
        flags={'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'1',
               'LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED':'1'}
        with (patch.dict(os.environ,flags),
              patch.object(RE,'get_conn',side_effect=self._open),
              patch.object(ORIGINAL_VIEWS,'approvals',return_value=projection)):
            displayed=RE.list_email_approvals(sent_history_limit=0,request=self.iris)
        row=next(x for x in displayed['items'] if x['id']=='EML-IRIS-PENDING')
        self.assertTrue(row['needs_attention'])
        self.assertTrue(row['outbound_parent_verified'])
        self.assertTrue(row['legacy_parent_attention_resolved'])
        self.assertFalse(row['needs_attention_display'])
        # Missing AI provenance is no longer an approval restriction.
        # Actual thread/delivery warnings remain visible independently.
        self.assertFalse(row["ai_origin_blocked"])
        # Parent-thread attention was independently reconciled; without a
        # provenance-only alert the count is correctly zero.
        self.assertEqual(displayed['counts']['attention'],0)
        # If the safety projection provides no proof, the base persisted
        # warning must remain unchanged. Do not silently trust old data.
        with (patch.dict(os.environ,flags),
              patch.object(RE,'get_conn',side_effect=self._open),
              patch.object(ORIGINAL_VIEWS,'approvals',return_value={'items':[]})):
            unverified=RE.list_email_approvals(
                sent_history_limit=0,request=self.iris)
        old=next(x for x in unverified['items'] if x['id']=='EML-IRIS-PENDING')
        self.assertTrue(old['needs_attention'])
        self.assertNotIn('needs_attention_display',old)
        self.assertEqual(unverified['counts']['attention'],1)

    def test_held_draft_is_only_in_held_count_not_approval_or_exception(self):
        now = datetime.datetime.now(ZoneInfo("Asia/Shanghai")).strftime(
            "%Y-%m-%d %H:%M:%S")
        with self._open() as conn:
            conn.execute(
                """UPDATE email_outbox SET review_held_at=?,needs_attention=1
                   WHERE id='EML-IRIS-PENDING'""",(now,))
        with patch.object(RE,"get_conn",side_effect=self._open):
            payload=RE.list_email_approvals(sent_history_limit=0,request=self.iris)
        item=next(x for x in payload["items"] if x["id"]=="EML-IRIS-PENDING")
        self.assertTrue(item["review_held_at"])
        self.assertEqual(payload["counts"]["held"],1)
        self.assertEqual(payload["counts"]["awaiting_approval"],0)
        self.assertEqual(payload["counts"]["attention"],0)

    def test_central_approval_queue_and_counts_are_per_employee(self):
        with patch.object(RE,"get_conn",side_effect=self._open):
            alex = RE.list_email_approvals(sent_history_limit=20,request=self.alex)
            iris = RE.list_email_approvals(sent_history_limit=20,request=self.iris)
        alex_ids={x["id"] for x in alex["items"]}
        iris_ids={x["id"] for x in iris["items"]}
        self.assertEqual(alex_ids,{"EML-ALEX-PENDING","EML-LEGACY-PENDING"})
        self.assertEqual(iris_ids,{"EML-IRIS-PENDING"})
        self.assertEqual(alex["counts"]["awaiting_approval"],2)
        self.assertEqual(iris["counts"]["awaiting_approval"],1)
        self.assertEqual(alex["counts"]["sent"],2)
        self.assertEqual(iris["counts"]["sent"],1)
        self.assertEqual({x["id"] for x in alex["sent_history"]},
                         {"EML-ALEX-SENT","EML-LEGACY-SENT"})
        self.assertEqual({x["id"] for x in iris["sent_history"]},{"EML-IRIS-SENT"})
        conn=self._open()
        try:
            alex_sidecar=ORIGINAL_VIEWS.approvals(conn,IDENTITY.ALEX_ID)
            iris_sidecar=ORIGINAL_VIEWS.approvals(conn,IRIS)
        finally:
            conn.close()
        self.assertEqual({x["id"] for x in alex_sidecar["items"]},alex_ids)
        self.assertEqual({x["id"] for x in iris_sidecar["items"]},iris_ids)

    def test_held_reason_is_employee_scoped_and_not_an_active_approval(self):
        """Both legacy 4180 and scoped employee view protect held mail."""
        timestamp="2026-11-24 10:35:03"
        with self._open() as conn:
            for eid,reason in (
                    ("EML-ALEX-PENDING","销售邮箱禁止作为冷开发转介"),
                    ("EML-IRIS-PENDING","本人挂起待审核；不批准、不排程")):
                conn.execute("""UPDATE email_outbox
                    SET review_held_at=? WHERE id=?""",(timestamp,eid))
                SV.log_change(conn,"email_outbox",eid,
                    "review_held_at",None,timestamp,
                    reason=reason,actor="test_worker")
            conn.commit()
        with patch.object(RE,"get_conn",side_effect=self._open):
            alex=RE.list_email_approvals(sent_history_limit=0,request=self.alex)
            iris=RE.list_email_approvals(sent_history_limit=0,request=self.iris)
        self.assertEqual(alex["counts"]["held"],1)
        self.assertEqual(iris["counts"]["held"],1)
        self.assertEqual(alex["counts"]["awaiting_approval"],1)
        self.assertEqual(iris["counts"]["awaiting_approval"],0)
        a=next(x for x in alex["items"] if x["id"]=="EML-ALEX-PENDING")
        i=next(x for x in iris["items"] if x["id"]=="EML-IRIS-PENDING")
        self.assertEqual(a["hold_audit_reason"],"销售邮箱禁止作为冷开发转介")
        self.assertEqual(i["hold_audit_reason"],"本人挂起待审核；不批准、不排程")
        self.assertNotIn("EML-IRIS-PENDING",{x["id"] for x in alex["items"]})
        self.assertNotIn("EML-ALEX-PENDING",{x["id"] for x in iris["items"]})
        with self._open() as conn:
            aview=ORIGINAL_VIEWS.approvals(conn,IDENTITY.ALEX_ID)
            iview=ORIGINAL_VIEWS.approvals(conn,IRIS)
        aheld=next(x for x in aview["items"] if x["id"]=="EML-ALEX-PENDING")
        iheld=next(x for x in iview["items"] if x["id"]=="EML-IRIS-PENDING")
        self.assertEqual(aheld["hold_audit_reason"],a["hold_audit_reason"])
        self.assertEqual(iheld["hold_audit_reason"],i["hold_audit_reason"])

    def test_held_mail_has_separate_page_no_old_review_actions(self):
        appjs=(Path(__file__).resolve().parent.parent/"web"/"app.js").read_text("utf-8")
        index=(Path(__file__).resolve().parent.parent/"web"/"index.html").read_text("utf-8")
        self.assertIn('data-view="held"',index)
        self.assertIn('id="view-held"',index)
        self.assertIn('function renderHeldEmails(',appjs)
        self.assertIn('function heldEmailExplanation(',appjs)
        self.assertIn('review_held_at',appjs)
        self.assertIn('id="heldEmailSearch"',appjs)
        self.assertIn('id="heldPageJump"',appjs)
        self.assertIn('id="openHeldEmails"',appjs)
        # No suspended email card list is rendered inside actionable approval
        # page, despite retaining the historic EML + reason in its own page.
        self.assertNotIn('details class="approval-history approval-held"',appjs)

    def test_sent_history_open_counts_are_visible_only_to_matching_owner(self):
        with self._open() as conn:
            ENG.migrate_empty_schema(conn)
            conn.execute("""INSERT INTO contacts(id,customer_id,name,email)
                VALUES('CON-IRIS-SENT','CUS-IRIS','Example recipient',
                'buyer@example.test')""")
            conn.execute("""UPDATE email_outbox SET contact_id='CON-IRIS-SENT'
                WHERE id='EML-IRIS-SENT'""")
            conn.execute("""INSERT INTO email_engagement_manifests(
                email_id,customer_id,contact_id,sender_user_id,rendered_hash,
                policy_version,created_at_utc,enabled)
                VALUES('EML-IRIS-SENT','CUS-IRIS','CON-IRIS-SENT',?,
                ?,'synthetic','2026-11-17T12:00:00+00:00',1)""",
                (IRIS,"a"*64))
            conn.execute("""INSERT INTO email_engagement_rollups(
                email_id,first_open_utc,last_open_utc,open_requests,
                unique_open_windows,click_requests,qualified_clicks,
                unique_clicked_links,updated_at_utc)
                VALUES('EML-IRIS-SENT','2026-11-17T12:01:00+00:00',
                '2026-11-17T12:04:00+00:00',3,2,0,0,0,
                '2026-11-17T12:04:00+00:00')""")
        with patch.object(RE,"get_conn",side_effect=self._open):
            iris=RE.list_email_approvals(sent_history_limit=100,request=self.iris)
            alex=RE.list_email_approvals(sent_history_limit=100,request=self.alex)
        observed=next(x for x in iris["sent_history"] if x["id"]=="EML-IRIS-SENT")
        self.assertEqual(observed["open_requests"],3)
        self.assertEqual(observed["unique_open_windows"],2)
        self.assertEqual(observed["tracking_enabled"],1)
        self.assertEqual(iris["sent_history_limit"],100)
        self.assertNotIn("EML-IRIS-SENT",{x["id"] for x in alex["sent_history"]})
        with self._open() as conn:
            personal=ORIGINAL_VIEWS.approvals(conn,IRIS,sent_history_limit=100)
        self.assertEqual(personal["sent_history"][0]["open_requests"],3)
        self.assertEqual(personal["sent_history"][0]["tracking_enabled"],1)

    def test_navbar_pulse_counts_only_visible_email_and_whatsapp_reviews(self):
        """Pulse must not count Iris drafts in Alex's navbar or vice versa."""
        conn=self._open()
        try:
            conn.execute("""UPDATE email_outbox SET review_held_at='2026-11-04 10:00:00'
                            WHERE id='EML-ALEX-PENDING'""")
            rows=(
                ('WA-ALEX-PENDING','CUS-ALEX',IDENTITY.ALEX_ID),
                ('WA-LEGACY-PENDING','CUS-ALEX',None),
                ('WA-IRIS-PENDING','CUS-IRIS',IRIS),
            )
            for wa_id,customer,owner in rows:
                conn.execute("""INSERT INTO whatsapp_outbox
                    (id,customer_id,status,approval_status,sales_owner_user_id,
                     recipient_name,phone_e164,message,send_at_beijing,content_hash,
                     created_at,updated_at)
                    VALUES(?,?,'awaiting_approval','awaiting_approval',?,
                           'Synthetic Buyer','+10000000000','Test only',
                           '2026-11-04 11:00:00','fake-content-hash',?,?)""",
                    (wa_id,customer,owner,'2026-11-04 09:00:00','2026-11-04 09:00:00'))
            conn.commit()
        finally:
            conn.close()
        with patch.object(APP,'get_conn',side_effect=self._open), \
             patch.object(RE,'get_conn',side_effect=self._open), \
             patch.object(RW,'get_conn',side_effect=self._open):
            alex_pulse=APP.ui_pulse(request=self.alex)
            iris_pulse=APP.ui_pulse(request=self.iris)
            alex_email=RE.list_email_approvals(sent_history_limit=0,request=self.alex)
            iris_email=RE.list_email_approvals(sent_history_limit=0,request=self.iris)
            alex_wa=RW.list_whatsapp_approvals(request=self.alex)
            iris_wa=RW.list_whatsapp_approvals(request=self.iris)
        self.assertEqual(alex_pulse['approvals']['email'],1)
        self.assertEqual(alex_pulse['approvals']['whatsapp'],2)
        self.assertEqual(alex_pulse['approvals']['count'],3)
        self.assertEqual(iris_pulse['approvals']['email'],1)
        self.assertEqual(iris_pulse['approvals']['whatsapp'],1)
        self.assertEqual(iris_pulse['approvals']['count'],2)
        for pulse,email,wa in (
            (alex_pulse,alex_email,alex_wa),(iris_pulse,iris_email,iris_wa)
        ):
            expected=email['counts']['draft']+email['counts']['awaiting_approval']
            expected+=wa['counts']['draft']+wa['counts']['awaiting_approval']
            self.assertEqual(pulse['approvals']['count'],expected)
        self.assertEqual({x['id'] for x in alex_wa['items']},
                         {'WA-ALEX-PENDING','WA-LEGACY-PENDING'})
        self.assertEqual({x['id'] for x in iris_wa['items']},{'WA-IRIS-PENDING'})
        self.assertNotIn('EML-ALEX-PENDING',
                         {x['id'] for x in alex_email['items']
                          if not x.get('review_held_at')})

    def test_customer_outbox_list_hides_foreign_drafts_but_not_shared_customer(self):
        with patch.object(RE,"get_conn",side_effect=self._open):
            alex = RE.list_customer_email_outbox("CUS-IRIS",request=self.alex)
            iris = RE.list_customer_email_outbox("CUS-IRIS",request=self.iris)
        self.assertEqual(alex["items"],[])
        self.assertEqual({x["id"] for x in iris["items"]},
                         {"EML-IRIS-PENDING","EML-IRIS-SENT"})

    def test_direct_draft_and_attachment_reads_are_owner_only(self):
        with patch.object(RE,"get_conn",side_effect=self._open):
            with self.assertRaises(HTTPException) as denied:
                RE.get_email_draft("EML-IRIS-PENDING",request=self.alex)
            self.assertEqual(denied.exception.status_code,404)
            own = RE.get_email_draft("EML-IRIS-PENDING",request=self.iris)
            self.assertEqual(own["sales_owner_user_id"],IRIS)
            with self.assertRaises(HTTPException) as attachment_denied:
                RE.preview_email_attachment("EML-IRIS-PENDING",0,request=self.alex)
            self.assertEqual(attachment_denied.exception.status_code,404)

    def test_v2_quality_preview_is_owner_only_and_readonly(self):
        before = self._open()
        try:
            original = tuple(before.execute(
                "SELECT id,status,approval_status,subject,body_text FROM email_outbox ORDER BY id"))
            count = before.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
        finally:
            before.close()
        with patch.object(RE.COMPANY_SCOPE, "selected_db", return_value=__import__("pathlib").Path(self.path)):
            own = RE.get_email_draft_quality_preview("EML-IRIS-PENDING",request=self.iris)
            self.assertEqual(own["email_id"],"EML-IRIS-PENDING")
            self.assertTrue(own["content_review_only"])
            self.assertEqual(own["send_permission"],"none")
            self.assertFalse(own["approval_granted"])
            self.assertEqual(own["mode"],"shadow_only")
            self.assertIn(own["quality_status"],("PASS_REVIEW","REVISE","HOLD","BLOCK"))
            with self.assertRaises(HTTPException) as other:
                RE.get_email_draft_quality_preview("EML-IRIS-PENDING",request=self.alex)
            self.assertEqual(other.exception.status_code,404)
            with self.assertRaises(HTTPException) as sent:
                RE.get_email_draft_quality_preview("EML-IRIS-SENT",request=self.iris)
            self.assertEqual(sent.exception.status_code,409)
            with self.assertRaises(HTTPException) as missing:
                RE.get_email_draft_quality_preview("EML-UNKNOWN",request=self.iris)
            self.assertEqual(missing.exception.status_code,404)
            with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
                with self.assertRaises(HTTPException) as unauth:
                    RE.get_email_draft_quality_preview(
                       "EML-IRIS-PENDING",request=signed_request(None))
                self.assertEqual(unauth.exception.status_code,401)
        after=self._open()
        try:
            rows=tuple(after.execute(
                "SELECT id,status,approval_status,subject,body_text FROM email_outbox ORDER BY id"))
            after_count=after.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
        finally:
            after.close()
        self.assertEqual(original,rows)
        self.assertEqual(count,after_count)

    def test_v2_quality_preview_http_is_owner_scoped_and_nonmutating(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from pathlib import Path
        app=FastAPI()
        @app.middleware("http")
        async def signed_mock_session(request,call_next):
            test_actor=request.headers.get("x-synthetic-actor")
            if test_actor in (IDENTITY.ALEX_ID,IRIS):
                request.state.crm_user_id=test_actor
            return await call_next(request)
        app.include_router(RE.router)
        with patch.object(RE.COMPANY_SCOPE,"selected_db",return_value=Path(self.path)), \
             patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            with TestClient(app) as client:
                url="/api/email-outbox/EML-IRIS-PENDING/quality-preview"
                own=client.get(url,headers={"x-synthetic-actor":IRIS})
                self.assertEqual(own.status_code,200,own.text)
                self.assertFalse(own.json()["approval_granted"])
                self.assertEqual(own.json()["send_permission"],"none")
                alien=client.get(url,headers={"x-synthetic-actor":IDENTITY.ALEX_ID})
                self.assertEqual(alien.status_code,404)
                unsigned=client.get(url)
                self.assertEqual(unsigned.status_code,401)
                sent=client.get("/api/email-outbox/EML-IRIS-SENT/quality-preview",
                                headers={"x-synthetic-actor":IRIS})
                self.assertEqual(sent.status_code,409)

    def test_legacy_null_owner_rows_belong_only_to_alex(self):
        with patch.object(RE,"get_conn",side_effect=self._open):
            legacy = RE.get_email_draft("EML-LEGACY-PENDING",request=self.alex)
            with self.assertRaises(HTTPException) as denied:
                RE.get_email_draft("EML-LEGACY-PENDING",request=self.iris)
        self.assertIsNone(legacy["sales_owner_user_id"])
        self.assertEqual(denied.exception.status_code,404)

    def test_sent_correspondence_stays_shared_while_iris_draft_stays_private(self):
        conn=self._open()
        now=datetime.datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("""INSERT INTO events(id,customer_id,channel,direction,
            subject,body,occurred_at_bj)
            VALUES('EVT-IRIS-SENT','CUS-IRIS','email','out',
            'Shared sent correspondence','Sent body remains visible on shared timeline',?)""",
            (now,))
        conn.execute("""INSERT INTO email_outbox(
            id,customer_id,status,approval_status,sales_owner_user_id,
            crm_event_id,subject,body_text,created_at,updated_at,sent_at)
            VALUES('EML-IRIS-SENT-EVENT','CUS-IRIS','sent','approved',?,
            'EVT-IRIS-SENT','Shared sent correspondence','Sent body',?,?,?)""",
            (IRIS,now,now,now))
        conn.commit()
        shared=TEAM_TIMELINE.shared_timeline(conn,IDENTITY.ALEX_ID,"CUS-IRIS",[])
        self.assertEqual([x["id"] for x in shared],["EVT-IRIS-SENT"])
        self.assertTrue(shared[0]["shared_email_readonly"])
        self.assertEqual(shared[0]["body"],
                         "Sent body remains visible on shared timeline")
        alex_private=ORIGINAL_DETAIL.mail_for_customer(conn,IDENTITY.ALEX_ID,"CUS-IRIS")
        iris_private=ORIGINAL_DETAIL.mail_for_customer(conn,IRIS,"CUS-IRIS")
        self.assertEqual(alex_private["items"],[])
        self.assertIn("EML-IRIS-PENDING",
                      {x["id"] for x in iris_private["items"]})
        conn.close()

    def test_missing_signed_identity_fails_closed_when_multiuser_auth_is_enabled(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}), \
             patch.object(RE,"get_conn",side_effect=self._open):
            with self.assertRaises(HTTPException) as denied:
                RE.list_email_approvals(sent_history_limit=0,request=signed_request(None))
        self.assertEqual(denied.exception.status_code,401)


if __name__ == "__main__":
    unittest.main()
