"""Synthetic 40+ intake and employee ownership tests; no real search or mail."""
import os
import sqlite3
import unittest
from unittest.mock import patch

import db
import email_outbox_service as EOS
import lanjing_employee_sender_provisioning as PROVISION
import multi_sales_mailbox as MAIL
import multi_sales_signature_settings as SIGNATURES
import lanjing_intake_research_service as RESEARCH
import lanjing_intake_trial_service as TRIAL
import lanjing_verified_research_outreach_service as COPY
import provider_efficiency_guard as EFFICIENCY
import provider_skill_retrieval as SKILL_SOURCES
import approval_budget_service as APPROVAL
import multi_sales_email_policy as PERSONAL


class EmployeeIntakeParityTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
                             VALUES('usr_iris_test','iris@lanjingchemical.com',
                                    'Iris','sales','active')""")
        self.conn.execute("""INSERT INTO channel_accounts
            (id,company_id,channel,address_normalized,verification_status,
             health_status,enabled)
            VALUES('MAIL-IRIS','LANJING','email','iris@lanjingchemical.com',
                   'verified','healthy',0)""")
        self.conn.execute("""INSERT INTO user_channel_bindings
            (user_id,account_id,permission,is_default,active)
            VALUES('usr_iris_test','MAIL-IRIS','owner',1,1)""")
        self.conn.execute("""INSERT INTO crm_user_preferences
            (user_id,default_email_account_id) VALUES
            ('usr_iris_test','MAIL-IRIS')""")
        self.conn.execute("""INSERT INTO mailbox_transport_profiles(
            mailbox_account_id,provider_type,status,version)
            VALUES('MAIL-IRIS','email_mcp','ready',1)""")
        self.conn.execute("""INSERT INTO customers
            (id,name,country,owner_user_id,source_primary,status,
             excluded,exclude_reason,created_at,updated_at)
            VALUES('CUS-IRIS','Synthetic Iris Masterbatch Ltd','Turkey',
                   'usr_iris_test','Customer Intake','待背调',
                   1,?,'now','now')""",(RESEARCH.INTAKE.HOLD,))
        self.conn.commit()
        self.env=patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING",
                                        "CRM_NATIVE_EMPLOYEE_ROUTING":"1",
                                        "CRM_MULTI_USER_AUTH":"1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.conn.close()

    def test_verified_employee_gets_own_signature_and_ready_transport(self):
        result=PROVISION.reconcile(self.conn)
        self.assertEqual(result["signatures_created"],1)
        self.assertEqual(result["verified_accounts_enabled"],1)
        self.assertEqual(PROVISION.reconcile(self.conn)["signatures_created"],0)
        sig=self.conn.execute("SELECT signature_text FROM email_account_signatures "
                              "WHERE account_id='MAIL-IRIS'").fetchone()[0]
        self.assertIn("Iris",sig)
        self.assertIn("iris@lanjingchemical.com",sig)
        self.assertNotIn("Alex Li",sig)
        saved=self.conn.execute(
            "SELECT signature_html,show_logo FROM email_account_signatures "
            "WHERE account_id='MAIL-IRIS'").fetchone()
        self.assertEqual(saved["show_logo"],1)
        self.assertIn("lanjing-email-signature.png",saved["signature_html"])
        self.assertIn(
            'src="https://lanjingchemical.com/template/default/images/brand/lanjing-email-signature.png"',
            saved["signature_html"])
        self.assertIn('href="https://lanjingchemical.com/"',
                      saved["signature_html"])
        self.assertIn("<table",saved["signature_html"])
        self.assertEqual(self.conn.execute(
            "SELECT enabled FROM channel_accounts WHERE id='MAIL-IRIS'"
        ).fetchone()[0],1)
        snapshot=PERSONAL.ai_sender_context(self.conn,"CUS-IRIS")
        self.assertEqual(snapshot["user_id"],"usr_iris_test")
        self.assertEqual(snapshot["mailbox_account_id"],"MAIL-IRIS")
        self.assertTrue(snapshot["signature_hash"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_logo_only_update_preserves_saved_text_and_restyles_only_safe_drafts(self):
        PROVISION.reconcile(self.conn)
        original=self.conn.execute(
            "SELECT signature_text FROM email_account_signatures "
            "WHERE account_id='MAIL-IRIS'").fetchone()[0]
        SIGNATURES.save(self.conn,"usr_iris_test","MAIL-IRIS",
                        signature_text=original,show_logo=False)
        old=MAIL.signature_snapshot(self.conn,"MAIL-IRIS")
        self.assertNotIn("<img",old["signature_html"])
        for eid,status in (("EML-PENDING","awaiting_approval"),
                           ("EML-APPROVED","approved"),
                           ("EML-SCHEDULED","scheduled"),
                           ("EML-CUSTOM","awaiting_approval")):
            body_text="Hello fictional buyer\n\n"+original
            body_html="<p>Hello fictional buyer</p>"+old["signature_html"]
            self.conn.execute(
                """INSERT INTO email_outbox(
                    id,customer_id,mailbox_account_id,sales_owner_user_id,
                    status,approval_status,to_addr,subject,body_text,body_html,
                    signature_snapshot_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (eid,"CUS-IRIS","MAIL-IRIS","usr_iris_test",status,
                 "approved" if status=="approved" else "awaiting_approval",
                 "fictional@example.test","Example",body_text,body_html,
                 old["snapshot_hash"]),
            )
            record=dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone())
            digest=EOS.compute_content_hash(record)
            self.conn.execute(
                "UPDATE email_outbox SET content_hash=?,approved_content_hash=? WHERE id=?",
                (digest,digest if status=="approved" else None,eid))
        self.conn.execute("""UPDATE email_outbox SET body_html=body_html||
             (SELECT signature_html FROM email_account_signatures
              WHERE account_id='MAIL-IRIS') WHERE id='EML-CUSTOM'""")
        altered=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-CUSTOM'").fetchone())
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-CUSTOM'",
                          (EOS.compute_content_hash(altered),))
        self.conn.commit()
        before={r["id"]:dict(r) for r in self.conn.execute(
            "SELECT * FROM email_outbox")}
        result=SIGNATURES.save(
            self.conn,"usr_iris_test","MAIL-IRIS",
            signature_text=original,show_logo=True)
        self.assertEqual(result["drafts_restyled"],2)
        self.assertEqual(result["approvals_revoked"],1)
        new=MAIL.signature_snapshot(self.conn,"MAIL-IRIS")
        self.assertEqual(new["signature_text"],original)
        self.assertIn("lanjing-email-signature.png",new["signature_html"])
        for eid in ("EML-PENDING","EML-APPROVED"):
            row=dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone())
            self.assertEqual(row["body_text"],before[eid]["body_text"])
            self.assertEqual(row["to_addr"],before[eid]["to_addr"])
            self.assertEqual(row["body_html"],
                             before[eid]["body_html"].replace(
                                 old["signature_html"],new["signature_html"]))
            self.assertEqual(row["signature_snapshot_hash"],new["snapshot_hash"])
            self.assertEqual(row["content_hash"],EOS.compute_content_hash(row))
            self.assertEqual(row["approval_status"],"awaiting_approval")
            self.assertIsNone(row["approved_content_hash"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-APPROVED'"
        ).fetchone()[0],"awaiting_approval")
        for eid in ("EML-SCHEDULED","EML-CUSTOM"):
            self.assertEqual(dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone()),
                             before[eid])

    def test_manual_disable_is_not_silently_reenabled(self):
        self.conn.execute("""INSERT INTO change_log(
            entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
            VALUES('channel_accounts','MAIL-IRIS','enabled',
                   '1','0','web','employee disabled account','now')""")
        result=PROVISION.reconcile(self.conn)
        self.assertEqual(result["verified_accounts_enabled"],0)
        self.assertEqual(self.conn.execute(
            "SELECT enabled FROM channel_accounts WHERE id='MAIL-IRIS'"
        ).fetchone()[0],0)

    def test_provider_sees_iris_identity_and_produces_immutable_sender_binding(self):
        PROVISION.reconcile(self.conn)
        captured=[]
        def fake_provider(context):
            captured.append(context)
            return {
                "suggested_subject":"Polymer additive supply for masterbatches",
                "suggested_body":("Hello Synthetic Team, I am Iris from "
                    "Qingdao Lanjing Chemical, a trading supplier of "
                    "polymer additives. May I share specifications or speak "
                    "with the colleague responsible for polymer additive "
                    "sourcing if it is relevant to your company? Best regards,"),
                "confidence":0.93,"focus_products":[],"risk_flags":[]}
        c=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-IRIS'").fetchone())
        contact={"email":"info@synthetic-iris.com","role_class":"销售",
                 "source":"Agent官网研究:https://synthetic-iris.com/contact"}
        info={}
        with patch.object(COPY.AIP,"provider_status",
                          return_value={"callable":True,"mode":"codex"}),\
             patch.object(COPY.AIP,"generate_initial_outreach",
                          side_effect=fake_provider),\
             patch.object(COPY.LBC,"provider_context",return_value={
                 "product_policy":{"sellable_product_catalog":[]}}),\
             patch.object(COPY.LBC,"validate_customer_facing_text",return_value=[]),\
             patch.object(COPY.FIRST,"copy_errors",return_value=[]),\
             patch.object(EFFICIENCY,"can_attempt",return_value=True),\
             patch.object(EFFICIENCY,"mark"),\
             patch.object(SKILL_SOURCES,"source_revision",return_value="test"):
            subject,body,origin=COPY._ai_first_touch_copy(
                self.conn,c,contact,rejection_info=info,
                warm_context={"full_historical_relationship":{
                    "explicit_customer_referral":{"known":False},
                    "historical_company":"LUOKE"},
                    "evidence":[]},trial_inquiry_mode=True)
        self.assertEqual(origin,"ai_provider")
        self.assertTrue(subject and body)
        self.assertEqual(captured[0]["company_identity"]["sender_name"],"Iris")
        self.assertEqual(captured[0]["company_identity"]["sender_email"],
                         "iris@lanjingchemical.com")
        self.assertEqual(captured[0]["company_identity"]["sender_tel"],"")
        self.assertEqual(info["sender_binding"]["user_id"],"usr_iris_test")
        self.assertEqual(info["sender_binding"]["mailbox_account_id"],"MAIL-IRIS")

    def test_name_only_domain_needs_strong_first_party_html_not_search_snippet(self):
        self.assertIsNone(self.conn.execute(
            "SELECT domain FROM customers WHERE id='CUS-IRIS'").fetchone()[0])
        customer=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-IRIS'").fetchone())
        weak=lambda *a,**kw:{"status":"verified","resolution":{
            "domain":"synthetic-iris.example.com","confidence":"medium",
            "evidence":{"homepage_match":False,"website_pages_checked":0}}}
        self.assertFalse(RESEARCH.resolve_missing_domain(
            self.conn,customer,resolver=weak)["ok"])
        strong=lambda *a,**kw:{"status":"verified","resolution":{
            "domain":"synthetic-iris.com","confidence":"high",
            "evidence":{"homepage_match":True,"website_pages_checked":2}}}
        result=RESEARCH.resolve_missing_domain(
            self.conn,customer,resolver=strong)
        self.assertTrue(result["ok"])
        self.assertEqual(result["domain"],"synthetic-iris.com")
        self.assertEqual(self.conn.execute(
            "SELECT domain FROM customers WHERE id='CUS-IRIS'").fetchone()[0],
            "synthetic-iris.com")
        self.assertEqual(self.conn.execute(
            "SELECT excluded FROM customers WHERE id='CUS-IRIS'").fetchone()[0],1)

    def test_domain_collision_prevents_duplicate_customer_claim(self):
        self.conn.execute("""INSERT INTO customers(id,name,domain,status)
            VALUES('CUS-EXISTING','Already exists','synthetic-iris.com','待开发')""")
        customer=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-IRIS'").fetchone())
        result=RESEARCH.resolve_missing_domain(
            self.conn,customer,resolver=lambda *a,**kw:{
                "status":"verified","resolution":{
                    "domain":"synthetic-iris.com","confidence":"high",
                    "evidence":{"homepage_match":True,"website_pages_checked":2}}})
        self.assertEqual(result["reason"],
                         "official_domain_conflicts_with_existing_customer")
        self.assertIsNone(self.conn.execute(
            "SELECT domain FROM customers WHERE id='CUS-IRIS'").fetchone()[0])

    def test_research_batch_does_not_stop_at_first_unresolved_name(self):
        calls=[
            {"action":"retry"},{"action":"researched"},{"action":"needs_human"},
            {"action":"idle"}]
        with patch.object(RESEARCH,"run_once",side_effect=calls) as runner:
            result=RESEARCH.run_batch(limit=5)
        self.assertEqual(runner.call_count,4)
        self.assertEqual(result["researched"],1)

    def test_trial_batch_processes_more_than_one_customer_without_sending(self):
        with patch.object(TRIAL,"run_once",side_effect=[
            {"action":"needs_human"},{"action":"draft_waiting_approval"},
            {"action":"idle"}]) as runner:
            result=TRIAL.run_batch(limit=3)
        self.assertEqual(runner.call_count,3)
        self.assertEqual(result["drafts_created"],1)
        self.assertFalse(result["sent"])

    def test_alex_pending_drafts_do_not_consume_iris_review_capacity(self):
        self.conn.execute("""INSERT INTO customers(id,name,owner_user_id)
            VALUES('CUS-ALEX-FAKE','Fake Alex account','usr_alex')""")
        for i in range(APPROVAL.EMAIL_CAP+3):
            self.conn.execute("""INSERT INTO email_outbox(
                id,customer_id,subject,status,approval_status,
                content_hash,created_at,updated_at)
                VALUES(?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (f'EML-A-{i:02d}','CUS-ALEX-FAKE','Fake','hash',
                 'now','now'))
        self.conn.commit()
        # Aggregate planning must remain open while Iris has capacity.
        self.assertTrue(APPROVAL.check(self.conn,"email")["allowed"])
        iris=APPROVAL.check(
            self.conn,"email",owner_user_id="usr_iris_test")
        self.assertTrue(iris["allowed"])
        self.assertEqual(iris["counts"]["email"],0)
        alex=APPROVAL.check(self.conn,"email",owner_user_id="usr_alex")
        self.assertFalse(alex["allowed"])
        self.assertGreaterEqual(alex["counts"]["email"],APPROVAL.EMAIL_CAP)
        # The ordinary cap is still enforced for every employee, including Iris.
        for i in range(APPROVAL.EMAIL_CAP):
            self.conn.execute("""INSERT INTO email_outbox(
                id,customer_id,sales_owner_user_id,
                status,approval_status,subject,content_hash,created_at,updated_at)
                VALUES(?,?,?,'awaiting_approval','awaiting_approval',
                       'Synthetic','hash','now','now')""",
                (f'EML-I-{i:02d}','CUS-IRIS','usr_iris_test'))
        self.assertFalse(APPROVAL.check(
            self.conn,"email",owner_user_id="usr_iris_test")["allowed"])


if __name__=="__main__":
    unittest.main()
