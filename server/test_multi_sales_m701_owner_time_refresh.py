"""M7-01: scoped, never-dispatch local-time refresh for employee drafts.

All tests use temporary fictional customer/email rows. No live CRM writes or SMTP.
"""
from __future__ import annotations

import unittest
from datetime import datetime,timedelta
import json
from zoneinfo import ZoneInfo

import email_outbox_service as EOS
import email_local_hours_policy as LOCAL_HOURS
import multi_sales_employee_smtp_worker as SMTP_WORKER
import services as SV
from importers.common import normalize_country
import multi_sales_original_views_m631 as VIEWS
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS


class EmployeeLocalTimeRefreshTests(unittest.TestCase):
    def setUp(self):
        fx=OriginalScopedEditTests(
            "test_original_email_signature_tab_is_private_and_revokes_only_own_draft")
        fx.setUp()
        self.fx=fx
        self.addCleanup(fx.doCleanups)
        self.c=fx.conn
        self.c.execute("""UPDATE customers SET country='United States',
             tz='America/New_York' WHERE id='CUS-IRIS'""")
        self.c.execute("""UPDATE email_outbox SET status='awaiting_approval',
             approval_status='awaiting_approval',approved_at=NULL,
             approved_by=NULL,approved_by_user_id=NULL,
             approved_content_hash=NULL,
             send_at_beijing='2025-10-01 04:00:00'
             WHERE id='EML-IRIS'""")
        before=self.row()
        self.digest=EOS.compute_content_hash(before)
        self.c.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-IRIS'",
                       (self.digest,))
        self.c.commit()
        self.path="/api/email-outbox/EML-IRIS/refresh-local-send-time"

    def row(self):
        return dict(self.c.execute(
            "SELECT * FROM email_outbox WHERE id='EML-IRIS'").fetchone())

    def refresh(self,digest=None):
        return self.fx.request("POST",self.path,{
            "expected_content_hash":self.digest if digest is None else digest})

    def test_view_exposes_expired_development_time_to_employee(self):
        own=VIEWS.approvals(self.c,IRIS)["items"]
        d=next(x for x in own if x["id"]=="EML-IRIS")
        self.assertTrue(d["development_local_hours_required"])
        self.assertTrue(d["planned_time_expired"])

    def test_refresh_replans_but_does_not_approve_schedule_or_change_thread(self):
        before=self.row()
        response=self.refresh()
        self.assertEqual(response.status_code,200,response.text)
        result=response.json()
        self.assertTrue(result["updated"])
        self.assertTrue(result["requires_reapproval"])
        self.assertFalse(result["remote_queued"])
        self.assertFalse(result["email_sent"])
        after=self.row()
        for field in ("to_addr","cc","subject","body_text","body_html",
                      "attachments_json","reply_to_inbound_id",
                      "in_reply_to","references_json","mailbox_account_id",
                      "sales_owner_user_id","customer_id"):
            self.assertEqual(before[field],after[field],field)
        self.assertEqual(after["status"],"awaiting_approval")
        self.assertEqual(after["approval_status"],"awaiting_approval")
        self.assertIsNone(after["approved_content_hash"])
        self.assertIsNone(after["approved_by_user_id"])
        self.assertNotEqual(after["content_hash"],before["content_hash"])
        planned=datetime.fromisoformat(after["send_at_beijing"])
        self.assertGreater(planned,datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None))
        has_queue=self.c.execute("""SELECT 1 FROM sqlite_master
            WHERE type='table' AND name='personal_email_handoff_intents'""").fetchone()
        if has_queue:
            self.assertEqual(self.c.execute(
                "SELECT count(*) FROM personal_email_handoff_intents").fetchone()[0],0)
        listed=VIEWS.approvals(self.c,IRIS)["items"]
        self.assertFalse(next(x for x in listed if x["id"]=="EML-IRIS")[
            "planned_time_expired"])

    def test_wrong_actor_and_stale_hash_are_refused_without_mutation(self):
        before=self.row()
        denied=self.fx.request("POST",
             "/api/email-outbox/EML-ALEX/refresh-local-send-time",
             {"expected_content_hash":self.digest})
        self.assertIn(denied.status_code,(403,404))
        stale=self.refresh("0"*64)
        self.assertEqual(stale.status_code,409,stale.text)
        self.assertEqual(self.row(),before)

    def test_scheduled_mail_cannot_be_retimed_even_with_matching_digest(self):
        self.c.execute("""UPDATE email_outbox SET status='scheduled',
             email_mcp_msgid='FICTITIOUS-JOB' WHERE id='EML-IRIS'""")
        self.c.commit()
        response=self.refresh()
        self.assertEqual(response.status_code,409,response.text)
        self.assertEqual(self.row()["status"],"scheduled")

    def test_previous_approval_invalidated_without_remote_queue(self):
        self.c.execute("""UPDATE email_outbox SET status='approved',
             approval_status='approved',approved_at='2025-09-30 11:00:00',
             approved_by=?,approved_by_user_id=?,approved_content_hash=?
             WHERE id='EML-IRIS'""",(IRIS,IRIS,self.digest))
        self.c.commit()
        response=self.refresh()
        self.assertEqual(response.status_code,200,response.text)
        d=self.row()
        self.assertEqual(d["status"],"awaiting_approval")
        self.assertIsNone(d["approved_at"])
        self.assertIsNone(d["approved_by_user_id"])
        self.assertIsNone(d["approved_content_hash"])

    def test_brasil_alias_with_null_timezone_refreshes_and_remains_unapproved(self):
        # Production regression: EML-0448's customer has country='Brasil'
        # (Portuguese spelling), tz=NULL and send_at_beijing=NULL.
        self.assertEqual(normalize_country("Brasil"), "巴西")
        self.assertEqual(SV.tz_for("Brasil",None),"America/Sao_Paulo")
        self.c.execute(
            "UPDATE customers SET country='Brasil',tz=NULL WHERE id='CUS-IRIS'")
        self.c.execute(
            "UPDATE email_outbox SET send_at_beijing=NULL WHERE id='EML-IRIS'")
        before=self.row()
        digest=EOS.compute_content_hash(before)
        self.c.execute(
            "UPDATE email_outbox SET content_hash=? WHERE id='EML-IRIS'",(digest,))
        self.c.commit()
        response=self.refresh(digest)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["tz"],"America/Sao_Paulo")
        revised=self.row()
        self.assertEqual(revised["status"],"awaiting_approval")
        self.assertIsNone(revised["approved_at"])
        self.assertIsNone(revised["scheduled_at"])
        self.assertIsNone(revised["sent_at"])
        self.assertIsNone(revised["email_mcp_msgid"])
        self.assertEqual(revised["content_hash"],EOS.compute_content_hash(revised))
        self.assertFalse(LOCAL_HOURS.plan_errors(self.c,revised,"schedule"))
        sao_paulo=datetime.fromisoformat(revised["send_at_beijing"]).replace(
            tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(ZoneInfo("America/Sao_Paulo"))
        self.assertLess(sao_paulo.weekday(),5)
        self.assertTrue(9<=sao_paulo.hour<=16)

    def test_unknown_country_without_timezone_still_fails_closed(self):
        self.c.execute(
            "UPDATE customers SET country='Undocumented Territory',tz=NULL "
            "WHERE id='CUS-IRIS'")
        self.c.commit()
        before=self.row()
        response=self.refresh()
        self.assertEqual(response.status_code,409,response.text)
        self.assertEqual(self.row(),before)

    def test_owner_confirmed_beijing_time_works_without_customer_timezone(self):
        # Regression: synthetic EML-0493 equivalent. Owner choosing Beijing
        # time is distinct from AI local-hours auto scheduling.
        self.c.execute("UPDATE customers SET country=NULL,tz=NULL WHERE id='CUS-IRIS'")
        self.c.commit()
        future=(datetime.now(ZoneInfo("Asia/Shanghai"))+timedelta(hours=6)
                ).strftime("%Y-%m-%d %H:%M")
        self.assertTrue(LOCAL_HOURS.plan_errors(self.c,self.row(),"approve"))
        changed=self.fx.request("PATCH","/api/email-outbox/EML-IRIS",{
            "expected_content_hash":self.digest,
            "send_at_beijing":future,
            "manual_send_time_override":True})
        self.assertEqual(changed.status_code,200,changed.text)
        updated=self.row()
        self.assertEqual(updated["send_at_beijing"],future)
        self.assertTrue(LOCAL_HOURS.owner_manual_time(updated))
        self.assertEqual(LOCAL_HOURS.plan_errors(self.c,updated,"approve"),[])
        self.assertEqual(LOCAL_HOURS.plan_errors(self.c,updated,"schedule"),[])
        self.assertEqual(LOCAL_HOURS.plan_errors(self.c,updated,"dispatch"),[])
        self.assertTrue(LOCAL_HOURS.plan_errors(self.c,updated,"send_now"))
        dispatch_clock=(datetime.fromisoformat(future)+timedelta(minutes=1)
                        ).strftime("%Y-%m-%d %H:%M")
        SMTP_WORKER._commercial_send_guard(self.fx.db,{
            "external_id":"EML-IRIS","owner_user_id":IRIS,
            "mailbox_account_id":"mail_iris_mock"},now_beijing=dispatch_clock)
        self.assertEqual(updated["content_hash"],EOS.compute_content_hash(updated))
        self.assertEqual(updated["status"],"awaiting_approval")
        self.assertIsNone(updated["approved_content_hash"])
        self.assertIsNone(updated["scheduled_at"])
        self.assertIsNone(updated["sent_at"])
        listing=next(x for x in VIEWS.approvals(self.c,IRIS)["items"]
                     if x["id"]=="EML-IRIS")
        self.assertTrue(listing["manual_send_time_override"])
        self.assertFalse(listing["development_local_hours_required"])
        other=self.fx.request("PATCH","/api/email-outbox/EML-IRIS",{
            "send_at_beijing":future,
            "manual_send_time_override":True},uid="usr_alex")
        self.assertIn(other.status_code,(403,404))

    def test_manual_slot_marker_cannot_follow_a_new_automatic_slot(self):
        future=(datetime.now(ZoneInfo("Asia/Shanghai"))+timedelta(hours=7)
                ).strftime("%Y-%m-%d %H:%M")
        self.c.execute("UPDATE customers SET country=NULL,tz=NULL WHERE id='CUS-IRIS'")
        self.c.commit()
        changed=self.fx.request("PATCH","/api/email-outbox/EML-IRIS",{
            "expected_content_hash":self.digest,"send_at_beijing":future,
            "manual_send_time_override":True})
        self.assertEqual(changed.status_code,200,changed.text)
        updated=self.row()
        wrong={**updated,"send_at_beijing":"2035-01-01 12:00"}
        self.assertFalse(LOCAL_HOURS.owner_manual_time(wrong))
        self.assertTrue(LOCAL_HOURS.plan_errors(self.c,wrong,"schedule"))
        stale=json.loads(updated["ai_metadata_json"])
        stale["owner_manual_send_time"]["source"]="ai_generated"
        wrong={**updated,"ai_metadata_json":json.dumps(stale)}
        self.assertFalse(LOCAL_HOURS.owner_manual_time(wrong))

    def test_missing_country_then_owner_confirmed_taiwan_location(self):
        # Synthetic reproduction of EML-0498: an imported business card may
        # have a +886 phone while its customer country/timezone are blank.
        # Refresh must fail closed until the human explicitly saves location.
        self.c.execute(
            "UPDATE customers SET country=NULL,tz=NULL WHERE id='CUS-IRIS'")
        self.c.commit()
        before=self.row()
        denied=self.refresh()
        self.assertEqual(denied.status_code,409,denied.text)
        self.assertEqual(self.row(),before)
        self.assertEqual(SV.tz_for("中国台湾"),"Asia/Taipei")
        self.assertEqual(SV.tz_for("台湾"),"Asia/Taipei")
        self.c.execute(
            "UPDATE customers SET country='中国台湾',tz='Asia/Taipei' "
            "WHERE id='CUS-IRIS'")  # Simulates explicit owner location save.
        self.c.commit()
        response=self.refresh()
        self.assertEqual(response.status_code,200,response.text)
        result=response.json()
        self.assertEqual(result["tz"],"Asia/Taipei")
        self.assertTrue(result["requires_reapproval"])
        self.assertFalse(result["remote_queued"])
        self.assertFalse(result["email_sent"])
        after=self.row()
        self.assertEqual(after["status"],"awaiting_approval")
        self.assertIsNone(after["approved_at"])
        self.assertIsNone(after["scheduled_at"])
        self.assertEqual(after["content_hash"],EOS.compute_content_hash(after))
        self.assertFalse(LOCAL_HOURS.plan_errors(self.c,after,"schedule"))
        beijing=datetime.fromisoformat(after["send_at_beijing"]).replace(
            tzinfo=ZoneInfo("Asia/Shanghai"))
        taipei=beijing.astimezone(ZoneInfo("Asia/Taipei"))
        self.assertLess(taipei.weekday(),5)
        self.assertTrue(9<=taipei.hour<=16)


if __name__=="__main__":
    unittest.main()
