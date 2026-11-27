"""Lanjing personal reply-AI scope tests; all mailbox and message data is synthetic."""
import os
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import db
import email_ai_service as AI
import lanjing_initial_outreach_service as LIO
import email_ai_sync as SYNC
import multi_sales_provider_attribution_m709 as EXECUTION_SOURCE
import multi_sales_original_reply_review_m702 as PERSONAL_REPLY
import multi_sales_mailbox as PERSONAL_MAIL
import email_outbox_service as OUTBOX


class PersonalReplyAIContextScopeTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        self.env=patch.dict(os.environ,{
            "CRM_NATIVE_EMPLOYEE_ROUTING":"1",
            "CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_MULTI_USER_AUTH":"0",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.brand=patch.object(AI.LBC,"PUBLIC_BRAND","lanjing")
        self.brand.start()
        self.addCleanup(self.brand.stop)
        for uid,email,name in (
            ("usr_iris_scope","iris@lanjingchemical.com","Iris"),
            ("usr_peer_scope","peer@lanjingchemical.com","Peer"),
        ):
            self.conn.execute(
                "INSERT INTO crm_users(id,username,display_name,role,status) VALUES(?,?,?,'sales','active')",
                (uid,email,name))
            aid="mail_"+name.lower()+"_scope"
            self.conn.execute(
                """INSERT INTO channel_accounts(id,company_id,channel,address_normalized,
                   verification_status,enabled) VALUES(?,'LANJING','email',?,'verified',1)""",
                (aid,email))
            self.conn.execute(
                "INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active) VALUES(?,?,'owner',1,1)",
                (uid,aid))
            self.conn.execute(
                "INSERT INTO crm_user_preferences(user_id,default_email_account_id) VALUES(?,?)",
                (uid,aid))
            self.conn.execute(
                """INSERT INTO email_account_signatures(account_id,signature_text,signature_html,
                   show_logo,version,updated_by_user_id,updated_at)
                   VALUES(?,?,?,0,1,?,'2026-11-03 09:00:00')""",
                (aid,f"Best regards,\\n{name}",f"<div>Best regards, {name}</div>",uid))
        self.conn.execute(
            """INSERT INTO customers(id,name,status,owner_user_id,created_at,updated_at)
               VALUES('C-IRIS','Synthetic Polymer Client','已回复','usr_iris_scope','now','now')""")
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email) VALUES('CT-IRIS','C-IRIS','Buyer','buyer@example.test')")
        self._event("EV-IN","email","in","Re: RFQ polymer additives","Synthetic inbound")
        self._event("EV-OWN","email","out","Re: RFQ polymer additives","Iris private thread")
        self._event("EV-ALEX","email","out","Re: RFQ polymer additives","Peer private thread")
        self._event("EV-WEB","web_form","in","Re: RFQ polymer additives","Shared public inquiry")
        self._outbox("E-PARENT","mail_iris_scope","usr_iris_scope","RFQ polymer additives","Iris original outbound")
        self._outbox("E-OWN","mail_iris_scope","usr_iris_scope","Re: RFQ polymer additives","Iris private thread","EV-OWN")
        self._outbox("E-ALEX","mail_peer_scope","usr_peer_scope","Re: RFQ polymer additives","Peer private thread","EV-ALEX")
        self.conn.execute(
            """INSERT INTO email_inbound(id,imap_folder,imap_uidvalidity,imap_uid,
               message_id,from_name,from_addr,to_json,cc_json,subject,body_text,
               received_at_bj,kind,match_status,customer_id,contact_id,outbox_id,
               event_id,mailbox_account_id,created_at,updated_at)
               VALUES('INB-IRIS','INBOX','gen-iris','11','<in-iris@example.test>',
               'Buyer','buyer@example.test','["iris@lanjingchemical.com"]','[]','Re: RFQ polymer additives',
               'Synthetic inbound','2026-11-03 09:00:00','reply','applied',
               'C-IRIS','CT-IRIS','E-PARENT','EV-IN','mail_iris_scope','now','now')""")
        self.conn.commit()

    def _event(self,eid,channel,direction,subject,body):
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,
               occurred_at_bj,subject,body,source,source_hash,created_at)
               VALUES(?,'C-IRIS',?,?, ?,'2026-11-03 09:00:00',?,?, 'test',?, 'now')""",
            (eid,channel,direction,
             '客户回复' if eid=='EV-IN' else '测试事件',
             subject,body,eid))

    def _outbox(self,eid,account,owner,subject,body,event_id=None):
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,crm_event_id,to_addr,subject,
               body_text,status,approval_status,mailbox_account_id,sales_owner_user_id,
               created_at,updated_at)
               VALUES(?,'C-IRIS',?,'buyer@example.test',?,?, 'sent','approved',?,?,'now','now')""",
            (eid,event_id,subject,body,account,owner))

    def tearDown(self):
        self.conn.close()

    def test_iris_context_includes_only_her_private_mail_and_shared_business_events(self):
        with (patch.object(AI.LBC,"provider_context",return_value={"company":{}}),
              patch.object(LIO,"_facts",return_value=({},{})),
              patch.object(LIO,"_restriction_errors",return_value=[])):
            _,context=AI.build_context(self.conn,"INB-IRIS")
        recent_bodies=[r["body"] for r in context["recent_history"]]
        thread_bodies=[r["body"] for r in context["thread_context"]["related_thread_events"]]
        self.assertIn("Iris private thread",recent_bodies)
        self.assertIn("Shared public inquiry",recent_bodies)
        self.assertNotIn("Peer private thread",recent_bodies)
        self.assertIn("Iris private thread",thread_bodies)
        self.assertIn("Shared public inquiry",thread_bodies)
        self.assertNotIn("Peer private thread",thread_bodies)
        self.assertEqual(context["thread_context"]["matched_outbound"]["id"],"E-PARENT")

    def test_foreign_mailbox_inbound_is_rejected_before_ai_context_is_built(self):
        self.conn.execute(
            "UPDATE email_inbound SET mailbox_account_id='mail_peer_scope' WHERE id='INB-IRIS'")
        with (patch.object(AI.LBC,"provider_context",return_value={"company":{}}),
              patch.object(LIO,"_facts",return_value=({},{})),
              patch.object(LIO,"_restriction_errors",return_value=[])):
            with self.assertRaises(AI.EmailAIServiceError):
                AI.build_context(self.conn,"INB-IRIS")

    def test_legacy_private_history_stays_outside_iris_provider_payload(self):
        private="FOREIGN_MAILBOX_PRIVATE_SENTINEL_DO_NOT_DISCLOSE"
        legacy={"evidence":[{"body":private,"source":"alex_private_mail"}],
                "contacts":[{"note":private}],"restrictions":[]}
        with (patch.object(AI.LBC,"provider_context",return_value={"company":{}}),
              patch.object(LIO,"_facts",return_value=({},legacy)),
              patch.object(LIO,"_restriction_errors",return_value=["manual_suppression_guard"])):
            _,context=AI.build_context(self.conn,"INB-IRIS")
        self.assertNotIn(private,json.dumps(context))
        self.assertEqual(context["legacy_customer_knowledge"],
                         {"suppression_guard_evaluated":True})
        self.assertIn("manual_suppression_guard",context["deterministic_restrictions"])

    def test_real_ai_pipeline_mock_creates_only_iris_thread_approval_draft(self):
        self.conn.execute("UPDATE email_inbound SET cc_json=?,references_json=? "
                          "WHERE id='INB-IRIS'",
                          ('["procurement@example.test"]','["<thread-before@example.test>"]'))
        self.conn.commit()
        seen=[]
        mock_analysis={
            "summary":"Synthetic buyer asked for product details.",
            "intent":"其他","requested_products":[],"requested_actions":["other"],
            "questions":[],"suggested_next_step":"Reply with a clarifying question.",
            "suggested_reply_subject":"Re: RFQ polymer additives",
            "suggested_reply_body":"Thank you for your reply. Which grades do you require?",
            "confidence":0.98,"risk_flags":[],
        }
        def provider(context):
            seen.append(context)
            return mock_analysis
        with (patch.object(AI.LBC,"provider_context",return_value={
                    "company":{},"product_policy":{"sellable_product_catalog":[]}}),
              patch.object(AI.LBC,"validate_customer_facing_text",return_value=[]),
              patch.object(LIO,"_facts",return_value=({},{"evidence":[]})),
              patch.object(LIO,"_restriction_errors",return_value=[]),
              patch.object(AI.AIP,"analyze",side_effect=provider),
              patch.object(AI.EAS,"auto_select",return_value={"requested":False}),
              patch.object(AI.ABS,"require_slot",return_value=None)):
            result=AI.analyze_inbound(self.conn,"INB-IRIS",create_draft=True)
            self.conn.commit()
        self.assertEqual(result["status"],"analyzed",result)
        self.assertTrue(result["created_draft"],result)
        self.assertEqual(len(seen),1)
        self.assertEqual(seen[0]["luoke_business_context"]["company"]["sender_email"],
                         "iris@lanjingchemical.com")
        self.assertNotIn("Peer private thread",json.dumps(seen[0]))
        outbox=[dict(r) for r in self.conn.execute(
            "SELECT * FROM email_outbox WHERE reply_to_inbound_id='INB-IRIS'")]
        self.assertEqual(len(outbox),1)
        draft=outbox[0]
        self.assertEqual(draft["sales_owner_user_id"],"usr_iris_scope")
        self.assertEqual(draft["mailbox_account_id"],"mail_iris_scope")
        self.assertEqual(draft["status"],"awaiting_approval")
        self.assertEqual(draft["approval_status"],"awaiting_approval")
        self.assertIsNone(draft["approved_at"])
        self.assertIsNone(draft["sent_at"])
        self.assertEqual(draft["in_reply_to"],"<in-iris@example.test>")
        self.assertIn("procurement@example.test",draft["cc"])
        self.assertIn("Iris",draft["body_text"])
        self.assertIn("Iris",draft["body_html"])
        self.assertNotIn("Peer private thread",json.dumps(draft))
        with (patch.object(AI.AIP,"analyze",side_effect=AssertionError("duplicate AI call")),
              patch.object(AI.LBC,"provider_context",return_value={
                    "company":{},"product_policy":{"sellable_product_catalog":[]}}),
              patch.object(LIO,"_facts",return_value=({},{"evidence":[]})),
              patch.object(LIO,"_restriction_errors",return_value=[])):
            repeated=AI.analyze_inbound(self.conn,"INB-IRIS",create_draft=True)
        self.assertTrue(repeated.get("reused"))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox WHERE reply_to_inbound_id='INB-IRIS'"
        ).fetchone()[0],1)

    def test_signed_employee_reply_action_reuses_ai_pipeline_and_frozen_thread(self):
        # Two paths share the exact same AI analysis/draft builder. Exercise
        # the employee modal's new handler with a file-backed COPY of this
        # wholly synthetic fixture; never open a real CRM file/provider.
        self.conn.execute("""UPDATE events SET event_type='客户回复'
                             WHERE id='EV-IN'""")
        self.conn.execute("""UPDATE email_inbound
            SET to_json='["iris@lanjingchemical.com"]',
                cc_json='["procurement@example.test"]',
                references_json='["<thread-before@example.test>"]'
            WHERE id='INB-IRIS'""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,event_id,
            action,note,kind,task_type,status,worker_state,is_send,
            assigned_user_id,created_at,updated_at)
            VALUES('TSK-AI-IRIS','C-IRIS','EV-IN',
              'Synthetic personal reply review',
              '【客户新回复待处理】\\n Synthetic', 'action','reply_review',
              'open','pending',0,'usr_iris_scope','2026-11-03 09:00:00',
              '2026-11-03 09:00:00')""")
        self.conn.commit()
        fd,path=tempfile.mkstemp(prefix="personal-ai-modal-",suffix=".sqlite")
        os.close(fd)
        try:
            copy=sqlite3.connect(path)
            self.conn.backup(copy);copy.close()
            def dbread():
                c=sqlite3.connect(path)
                c.row_factory=sqlite3.Row
                return c
            with dbread() as c:
                with patch.object(PERSONAL_REPLY.PROVIDER,"provider_status",
                                  return_value={"enabled":False,"configured":False}):
                    self.assertFalse(PERSONAL_REPLY._ai_ready(
                        c,'usr_iris_scope','INB-IRIS'))
                # Provider readiness is the only missing prerequisite here.
                with patch.object(PERSONAL_REPLY.PROVIDER,"provider_status",
                                  return_value={"enabled":True,"configured":True}):
                    self.assertTrue(PERSONAL_REPLY._ai_ready(
                        c,'usr_iris_scope','INB-IRIS'))
            raw={
                "summary":"Synthetic inquiry requires a technical answer.",
                "intent":"其他","requested_products":[],"requested_actions":["other"],
                "questions":[],"suggested_next_step":"Ask for required grades.",
                "suggested_reply_subject":"Re: RFQ polymer additives",
                "suggested_reply_body":"Thank you. Which polymer grades are required?",
                "confidence":0.99,"risk_flags":[],
            }
            prompts=[]
            def fake_provider(ctx):
                prompts.append(ctx)
                return raw
            with (
                patch.object(PERSONAL_REPLY.PROVIDER,"provider_status",
                             return_value={"enabled":True,"configured":True}),
                patch.object(AI.LBC,"provider_context",return_value={
                    "company":{},"product_policy":{"sellable_product_catalog":[]}}),
                patch.object(AI.LBC,"validate_customer_facing_text",return_value=[]),
                patch.object(LIO,"_facts",return_value=({},{"evidence":[]})),
                patch.object(LIO,"_restriction_errors",return_value=[]),
                patch.object(AI.AIP,"analyze",side_effect=fake_provider),
                patch.object(AI.EAS,"auto_select",
                             return_value={"requested":False}),
                patch.object(AI.ABS,"require_slot",return_value=None),
            ):
                response=PERSONAL_REPLY.analyze_personal_inbound(
                    path,'usr_iris_scope','INB-IRIS',
                    PERSONAL_REPLY.AnalyzeIn(create_draft=True))
                self.assertTrue(response["ok"],response)
                self.assertEqual(response["analysis"]["status"],"analyzed")
                self.assertFalse(response["email_sent"])
                self.assertEqual(len(prompts),1)
                self.assertEqual(prompts[0]["luoke_business_context"]
                    ["company"]["sender_email"],"iris@lanjingchemical.com")
                self.assertNotIn("Peer private thread",json.dumps(prompts[0]))
                again=PERSONAL_REPLY.analyze_personal_inbound(
                    path,'usr_iris_scope','INB-IRIS',
                    PERSONAL_REPLY.AnalyzeIn(create_draft=True))
            self.assertTrue(again["analysis"]["reused"])
            self.assertEqual(len(prompts),1)
            with dbread() as c:
                out=[dict(x) for x in c.execute("""SELECT * FROM email_outbox
                    WHERE reply_to_inbound_id='INB-IRIS'""")]
                self.assertEqual(len(out),1)
                msg=out[0]
                self.assertEqual(msg["mailbox_account_id"],"mail_iris_scope")
                self.assertEqual(msg["sales_owner_user_id"],"usr_iris_scope")
                self.assertEqual(msg["status"],"awaiting_approval")
                self.assertEqual(msg["approval_status"],"awaiting_approval")
                self.assertIsNone(msg["approved_at"])
                self.assertIsNone(msg["sent_at"])
                self.assertEqual(msg["in_reply_to"],"<in-iris@example.test>")
                self.assertEqual(json.loads(msg["references_json"]),
                    ["<thread-before@example.test>","<in-iris@example.test>"])
                self.assertIn("procurement@example.test",msg["cc"])
                self.assertIn("Iris",msg["body_text"])
                self.assertIn("Iris",msg["body_html"])
                self.assertNotIn("Peer private thread",json.dumps(msg))
                self.assertEqual(msg["content_hash"],
                                 OUTBOX.compute_content_hash(msg))
                signature=PERSONAL_MAIL.signature_snapshot(c,'mail_iris_scope')
                self.assertEqual(msg["signature_snapshot_hash"],
                                 signature["snapshot_hash"])
        finally:
            if os.path.exists(path):os.unlink(path)

    def test_personal_ai_saved_analysis_draft_and_human_draft_real_builders_are_unapproved(self):
        """No real provider or mail. Each mode reuses the actual draft builder."""
        self.conn.execute("UPDATE events SET event_type='客户回复' WHERE id='EV-IN'")
        self.conn.execute("""UPDATE email_inbound
            SET to_json='["iris@lanjingchemical.com"]',
                cc_json='["procurement@example.test"]',
                references_json='["<thread-before@example.test>"]'
            WHERE id='INB-IRIS'""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,event_id,
            action,note,kind,task_type,status,worker_state,is_send,
            assigned_user_id)
            VALUES('TSK-DRAFT-IRIS','C-IRIS','EV-IN','Review synthetic email',
              '【客户新回复待处理】 Synthetic','action','reply_review',
              'open','pending',0,'usr_iris_scope')""")
        self.conn.commit()
        for mode in ("analysis", "manual", "reanalyze"):
            fd,path=tempfile.mkstemp(prefix="personal-saved-analysis-",suffix=".sqlite")
            os.close(fd)
            try:
                output=sqlite3.connect(path)
                self.conn.backup(output);output.close()
                with sqlite3.connect(path) as work:
                    work.row_factory=sqlite3.Row
                    work.execute("PRAGMA foreign_keys=ON")
                    fake={
                        "summary":"Synthetic buyer requires clarity.",
                        "intent":"其他","requested_products":[],
                        "requested_actions":["other"],"questions":[],
                        "suggested_next_step":"Ask what grades are required.",
                        "suggested_reply_subject":"Re: RFQ polymer additives",
                        "suggested_reply_body":"Thank you. Which grades do you require?",
                        "confidence":0.99,"risk_flags":[],
                    }
                    with (
                        patch.object(AI.LBC,"provider_context",return_value={
                            "company":{},"product_policy":{"sellable_product_catalog":[]}}),
                        patch.object(AI.LBC,"validate_customer_facing_text",return_value=[]),
                        patch.object(LIO,"_facts",return_value=({}, {"evidence":[]})),
                        patch.object(LIO,"_restriction_errors",return_value=[]),
                        patch.object(AI.AIP,"analyze",return_value=fake),
                        patch.object(AI.EAS,"auto_select",return_value={"requested":False}),
                        patch.object(AI.ABS,"require_slot",return_value=None),
                    ):
                        analysis=AI.analyze_inbound(work,"INB-IRIS",create_draft=False)
                        self.assertEqual(analysis["status"],"analyzed",analysis)
                        self.assertIsNone(analysis.get("reply_outbox_id"))
                        work.commit()
                        if mode=="analysis":
                            with patch.object(AI.AIP,"analyze",
                                side_effect=AssertionError("saved draft must not call AI")):
                                result=PERSONAL_REPLY.current_analysis_draft_personal(
                                    path,"usr_iris_scope","INB-IRIS")
                        elif mode=="manual":
                            with patch.object(AI.AIP,"analyze",
                                side_effect=AssertionError("manual draft must not call AI")):
                                result=PERSONAL_REPLY.manual_analysis_draft_personal(
                                    path,"usr_iris_scope","INB-IRIS",
                                    PERSONAL_REPLY.ManualDraftIn(
                                        subject="Re: RFQ polymer additives",
                                        body_text="Please tell us which grades you require.",
                                        reason="Fictional human-authored reply"))
                        else:
                            reanalysis={**fake,"summary":
                                "Synthetic revised summary after human feedback."}
                            with (patch.object(PERSONAL_REPLY.PROVIDER,
                                  "provider_status",return_value={
                                      "configured":True,"enabled":True}),
                                  patch.object(AI.AIP,"analyze",
                                    return_value=reanalysis) as provider):
                                result=PERSONAL_REPLY.reanalyze_personal_inbound(
                                    path,"usr_iris_scope","INB-IRIS",
                                    PERSONAL_REPLY.ReanalyzeIn(
                                       feedback="The customer wants only grade details"))
                            provider.assert_called_once()
                            self.assertEqual(result["analysis"]["revision_no"],2)
                        self.assertTrue(result["ok"],result)
                        self.assertFalse(result["email_sent"])
                with sqlite3.connect(path) as verify:
                    verify.row_factory=sqlite3.Row
                    drafts=[dict(r) for r in verify.execute("""SELECT *
                      FROM email_outbox WHERE reply_to_inbound_id='INB-IRIS'""")]
                    if mode=="reanalyze":
                        self.assertEqual(drafts,[])
                        revision=verify.execute("""SELECT revision_no,created_by
                            FROM email_reply_analysis_revision
                            WHERE inbound_id='INB-IRIS'""").fetchone()
                        self.assertEqual(tuple(revision),(2,"usr_iris_scope"))
                        continue
                    self.assertEqual(len(drafts),1,mode)
                    draft=drafts[0]
                    self.assertEqual(draft["mailbox_account_id"],"mail_iris_scope")
                    self.assertEqual(draft["sales_owner_user_id"],"usr_iris_scope")
                    self.assertEqual(draft["status"],"awaiting_approval")
                    self.assertEqual(draft["approval_status"],"awaiting_approval")
                    self.assertIsNone(draft["approved_at"])
                    self.assertIsNone(draft["sent_at"])
                    self.assertIsNone(draft["smtp_message_id"])
                    self.assertIsNone(draft["email_mcp_msgid"])
                    self.assertEqual(draft["in_reply_to"],"<in-iris@example.test>")
                    self.assertEqual(draft["content_hash"],
                                     OUTBOX.compute_content_hash(draft))
                    self.assertIn("Iris",draft["body_text"])
                    self.assertNotIn("Peer private thread",json.dumps(draft))
            finally:
                if os.path.exists(path):os.unlink(path)

    def test_employee_reply_ai_denies_foreign_or_unverifiable_parent_before_provider(self):
        self.conn.execute("UPDATE events SET event_type='客户回复' WHERE id='EV-IN'")
        # Explicitly strip To/CC only for this negative test. The shared
        # worker's normal fixture now carries a real addressed To header.
        self.conn.execute("""UPDATE email_inbound SET to_json='[]'
            WHERE id='INB-IRIS'""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,event_id,
            action,note,kind,task_type,status,worker_state,is_send,
            assigned_user_id)
            VALUES('TSK-AI-DENY','C-IRIS','EV-IN','Synthetic review',
              '【客户新回复待处理】', 'action','reply_review',
              'open','pending',0,'usr_iris_scope')""")
        self.conn.commit()
        from fastapi import HTTPException
        with patch.object(PERSONAL_REPLY.REPLY_AI,"analyze_inbound",
                          side_effect=AssertionError("Never contact AI")) as provider:
            with self.assertRaises(HTTPException):
                PERSONAL_REPLY._ai_inbound(self.conn,"usr_iris_scope","INB-IRIS")
            # Recipient To/CC not proving employee email is intentional
            # fail-closed, even though IMAP reported account ownership.
            self.conn.execute("""UPDATE email_inbound
                SET to_json='["iris@lanjingchemical.com"]'
                WHERE id='INB-IRIS'""")
            inbound,*_=PERSONAL_REPLY._ai_inbound(
                self.conn,"usr_iris_scope","INB-IRIS")
            self.assertEqual(inbound["id"],"INB-IRIS")
            self.conn.execute("""UPDATE email_inbound
                SET mailbox_account_id='mail_peer_scope'
                WHERE id='INB-IRIS'""")
            with self.assertRaises(HTTPException):
                PERSONAL_REPLY._ai_inbound(self.conn,"usr_iris_scope","INB-IRIS")
            provider.assert_not_called()


    def test_shared_worker_rechecks_inbound_recipient_before_provider_call(self):
        self.conn.execute("""UPDATE email_inbound SET to_json='[]',cc_json='[]'
            WHERE id='INB-IRIS'""")
        self.conn.commit()
        fd,path=tempfile.mkstemp(prefix="lanjing-proof-",suffix=".sqlite")
        os.close(fd)
        try:
            target=sqlite3.connect(path)
            self.conn.backup(target);target.close()
            def connect():
                conn=sqlite3.connect(path,timeout=10)
                conn.row_factory=sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                return conn
            with (
                patch.object(SYNC,"get_conn",side_effect=connect),
                patch.object(SYNC,"lanjing_inbound_authorized",return_value=True),
                patch.object(SYNC.AIP,"provider_status",return_value={
                    "configured":True,"enabled":True,"callable":True}),
                patch.object(SYNC.INTAKE,"sync_once",return_value=None),
                patch.object(SYNC.INBOUND_BACKGROUND,"sync_once",return_value=None),
                patch.object(SYNC.CLARIFY,"reconcile_repeated_reach_questions",return_value=0),
                patch.object(SYNC.AIS,"analyze_inbound",
                             side_effect=AssertionError("Unverified inbound must not use AI")) as ai,
            ):
                result=SYNC.sync_once(limit=20)
            self.assertEqual(result["checked"],0)
            self.assertEqual(result["provenance_skipped"],1)
            self.assertEqual(result["analyzed"],0)
            ai.assert_not_called()
            with connect() as conn:
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM email_outbox WHERE reply_to_inbound_id='INB-IRIS'"
                    ).fetchone()[0],0)
        finally:
            if os.path.exists(path):os.unlink(path)

    def test_shared_worker_rolls_back_cross_mailbox_draft_after_provider(self):
        fd,path=tempfile.mkstemp(prefix="lanjing-approval-proof-",suffix=".sqlite")
        os.close(fd)
        try:
            target=sqlite3.connect(path)
            self.conn.backup(target);target.close()
            def connect():
                c=sqlite3.connect(path,timeout=10)
                c.row_factory=sqlite3.Row
                c.execute("PRAGMA foreign_keys=ON")
                return c
            def forged(conn,inbound_id,*,create_draft):
                conn.execute("""INSERT INTO email_outbox(
                    id,customer_id,reply_to_inbound_id,
                    mailbox_account_id,sales_owner_user_id,
                    to_addr,status,approval_status)
                    VALUES('EML-AI-CROSS','C-IRIS',?,
                      'mail_peer_scope','usr_peer_scope','buyer@example.test',
                      'awaiting_approval','awaiting_approval')""",
                    (inbound_id,))
                return {"status":"analyzed","created_draft":True,
                        "reply_outbox_id":"EML-AI-CROSS"}
            with (
                patch.object(SYNC,"get_conn",side_effect=connect),
                patch.object(SYNC,"lanjing_inbound_authorized",return_value=True),
                patch.object(SYNC.AIP,"provider_status",return_value={
                    "configured":True,"enabled":True,"callable":True}),
                patch.object(SYNC.INTAKE,"sync_once",return_value=None),
                patch.object(SYNC.INBOUND_BACKGROUND,"sync_once",return_value=None),
                patch.object(SYNC.CLARIFY,"reconcile_repeated_reach_questions",return_value=0),
                patch.object(SYNC.AIS,"analyze_inbound",side_effect=forged),
            ):
                result=SYNC.sync_once(limit=1)
            self.assertEqual(result["checked"],1)
            self.assertEqual(result["provenance_skipped"],1)
            self.assertEqual(result["drafts_created"],0)
            with connect() as conn:
                self.assertIsNone(conn.execute(
                    "SELECT id FROM email_outbox WHERE id='EML-AI-CROSS'"
                    ).fetchone())
        finally:
            if os.path.exists(path):os.unlink(path)

    def test_shared_reply_ai_worker_only_queues_current_owner_mailbox(self):
        self.conn.execute(
            """INSERT INTO email_inbound(id,imap_folder,imap_uidvalidity,imap_uid,
               message_id,from_name,from_addr,to_json,cc_json,subject,body_text,
               received_at_bj,kind,match_status,customer_id,contact_id,
               mailbox_account_id,created_at,updated_at)
               VALUES('INB-FOREIGN','INBOX','gen-peer','12','<in-peer@example.test>',
               'Buyer','buyer@example.test','[]','[]','Re: RFQ polymer additives',
               'Must not enter Iris AI queue','2026-11-03 09:01:00','reply','applied',
               'C-IRIS','CT-IRIS','mail_peer_scope','now','now')""")
        self.conn.commit()
        fd,path=tempfile.mkstemp(prefix="iris-ai-scope-",suffix=".sqlite")
        os.close(fd)
        try:
            target=sqlite3.connect(path)
            self.conn.backup(target)
            target.close()
            def connect():
                c=sqlite3.connect(path,timeout=10)
                c.row_factory=sqlite3.Row
                c.execute("PRAGMA foreign_keys=ON")
                return c
            analyzed=[]
            execution=[]
            def fake_provider(conn,inbound_id,**kw):
                analyzed.append(inbound_id)
                execution.append(EXECUTION_SOURCE.audit_value(
                    {"inbound_id":inbound_id},
                    task_name="analyze_customer_reply_v1"))
                return {"status":"analyzed","created_draft":False}
            with (
                patch.object(SYNC,"get_conn",side_effect=connect),
                patch.object(SYNC,"lanjing_inbound_authorized",return_value=True),
                patch.object(SYNC.AIP,"provider_status",return_value={
                    "configured":True,"enabled":True,"callable":True}),
                patch.object(SYNC.INTAKE,"sync_once",return_value=None),
                patch.object(SYNC.INBOUND_BACKGROUND,"sync_once",return_value=None),
                patch.object(SYNC.CLARIFY,"reconcile_repeated_reach_questions",return_value=0),
                patch.object(SYNC.AIS,"analyze_inbound",side_effect=fake_provider),
            ):
                result=SYNC.sync_once(limit=20)
            self.assertEqual(analyzed,["INB-IRIS"])
            self.assertEqual(execution[0]["actor_user_id"],"usr_iris_scope")
            self.assertEqual(execution[0]["trigger"],"background_reply_worker")
            self.assertEqual(execution[0]["mailbox_account_id"],
                             "mail_iris_scope")
            self.assertEqual(result["checked"],1)
            self.assertEqual(result["analyzed"],1)
        finally:
            if os.path.exists(path):os.unlink(path)


if __name__=="__main__":
    unittest.main()
