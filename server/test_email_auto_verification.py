"""Synthetic email DNS and stalled CRM mailbox recovery; never external DNS."""
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import db
import emailcheck as EC
import lanjing_development_activation_service as WARM
import lanjing_existing_remediation_service as REM
import crm_contact_research_service as RESEARCH
import worker_orchestrator_service as ORC
import multi_sales_commercial_lane as PERSONAL
import task_work_service as TASK_WORK
import lanjing_retained_task_scheduler as SCHED


class EmailDNSClassificationTests(unittest.TestCase):
    def _dns(self, content, rc=0):
        return SimpleNamespace(stdout=content,stderr="",returncode=rc)

    def test_dig_transient_servfail_is_not_no_mx(self):
        with patch.object(EC.shutil,"which",return_value="/usr/bin/dig"), \
             patch.object(EC.subprocess,"run",return_value=self._dns(
                 ";; ->>HEADER<<- opcode: QUERY, status: SERVFAIL, id: 22\n")):
            self.assertEqual(EC.mx_records("synthetic.example.invalid")[0],"error")
            result=EC.check("sales@synthetic.example.invalid")
        self.assertEqual(result["result"],"待核验")

    def test_dig_returns_real_mx_only_not_cname(self):
        txt=(";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n"
             "example.test. 300 IN CNAME mailprovider.test.\n"
             "mailprovider.test. 300 IN MX 5 mail.example.test.\n")
        with patch.object(EC.shutil,"which",return_value="/usr/bin/dig"), \
             patch.object(EC.subprocess,"run",return_value=self._dns(txt)):
            self.assertEqual(EC.mx_records("example.test"),("ok",["mail.example.test"]))
        with patch.object(EC.shutil,"which",return_value="/usr/bin/dig"), \
             patch.object(EC.subprocess,"run",return_value=self._dns(
                 txt.splitlines()[0]+"\n"+txt.splitlines()[1]+"\n")):
            self.assertEqual(EC.mx_records("example.test")[0],"none")

    def test_null_mx_means_no_mail_not_usable_mx(self):
        txt=(";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n"
             "example.test. 3600 IN MX 0 .\n")
        with patch.object(EC.shutil,"which",return_value="/usr/bin/dig"), \
             patch.object(EC.subprocess,"run",return_value=self._dns(txt)):
            self.assertEqual(EC.mx_records("example.test")[0],"none")

    def test_empty_or_failed_command_is_inconclusive_not_permanent(self):
        for txt,rc in [("",0),("",1)]:
            with self.subTest(rc=rc):
                with patch.object(EC.shutil,"which",return_value="/usr/bin/dig"), \
                     patch.object(EC.subprocess,"run",
                                  return_value=self._dns(txt,rc)):
                    self.assertEqual(EC.mx_records("example.test")[0],"error")


class StoredOfficialMailboxAutoRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root=tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.path=str(Path(self.root.name)/"fixture.db")
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO customers(id,name,domain,country,status,excluded,
                     created_at,updated_at)
               VALUES('CUS-DEMO','Synthetic Polymer Films',
                      'syntheticpolymer.test','India','待开发',0,
                      '2026-10-01 00:00:00','2026-10-01 00:00:00')""")
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,email,verify_result,
                     verify_note,source,is_do_not_send)
               VALUES('CON-DEMO','CUS-DEMO','info@syntheticpolymer.test',
                      '待核验',?, ?, 1)""",
            (RESEARCH.PENDING_VERIFY_NOTE,
             RESEARCH.SOURCE_PREFIX+":https://syntheticpolymer.test/contact"))
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
                     status,processing_state,auto_policy,attempt_index,
                     task_type,created_at,updated_at,last_worker_at)
               VALUES('TSK-DEMO','CUS-DEMO','Technical verification',
                      '2026-11-30 00:00:00','action','A','open','needs_human',
                      'human_review',3,?,
                      '2026-10-20 00:00:00','2026-10-20 00:00:00',
                      '2026-10-20 00:00:00')""",(REM.CONTACT,))
        self.conn.commit()
        self.mock_base=[
            patch.object(WARM.FIRST,"_facts",return_value=(
                {"id":"CUS-DEMO","domain":"syntheticpolymer.test"},
                {"company":{"legacy_customer_id":"LEGACY-DEMO"}})),
            patch.object(WARM.FIRST,"_restriction_errors",return_value=[]),
            patch.object(WARM.POOL,"_historical_research_allowed",return_value=True),
        ]

    def _mock_safety(self):
        return [x.start() for x in self.mock_base]

    def _stop_safety(self):
        for x in reversed(self.mock_base):x.stop()

    def test_auto_checks_stalled_official_mailbox_without_new_research(self):
        self._mock_safety()
        self.addCleanup(self._stop_safety)
        with patch.object(EC,"check",return_value={
                "result":"通过","mx_status":"ok"}) as checker:
            out=REM.auto_verify_stalled_official_mailboxes(self.conn,limit=1)
        self.assertEqual(out["verified"],1)
        checker.assert_called_once_with("info@syntheticpolymer.test",check_mx=True)
        contact=self.conn.execute(
            "SELECT verify_result,email_mx,is_do_not_send FROM contacts "
            "WHERE id='CON-DEMO'").fetchone()
        self.assertEqual(tuple(contact),("通过",1,0))
        task=self.conn.execute(
            "SELECT status,processing_state,attempt_index FROM tasks "
            "WHERE id='TSK-DEMO'").fetchone()
        self.assertEqual(tuple(task),("done","research_evidence_ready",3))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_new_official_candidate_pending_without_dnc_still_autoverifies(self):
        self.conn.execute("UPDATE contacts SET is_do_not_send=0 WHERE id='CON-DEMO'")
        self.conn.commit()
        self._mock_safety()
        self.addCleanup(self._stop_safety)
        with patch.object(EC,'check',return_value={'result':'通过','mx_status':'ok'}):
            out=REM.auto_verify_stalled_official_mailboxes(self.conn,limit=1)
        self.assertEqual(out['verified'],1)
        item=self.conn.execute("""SELECT is_do_not_send,verify_result,email_mx
            FROM contacts WHERE id='CON-DEMO'""").fetchone()
        self.assertEqual(tuple(item),(0,'通过',1))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_dns_outage_stays_unverified_and_gets_auto_cooldown(self):
        self._mock_safety();self.addCleanup(self._stop_safety)
        with patch.object(EC,"check",return_value={
                "result":"待核验","mx_status":"error"}):
            out=REM.auto_verify_stalled_official_mailboxes(self.conn,limit=1)
        self.assertEqual(out["checked"],1)
        self.assertEqual(out["verified"],0)
        task=dict(self.conn.execute("SELECT * FROM tasks WHERE id='TSK-DEMO'").fetchone())
        self.assertEqual(task["processing_state"],"contact_verify_cooldown")
        self.assertEqual(task["attempt_index"],3)
        self.assertGreater(task["next_worker_at"],db.now_str())
        self.assertEqual(REM.auto_verify_stalled_official_mailboxes(
            self.conn,limit=1)["checked"],0)
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-DEMO'").fetchone()[0],1)

    def test_old_no_mx_is_recheckable_but_not_an_optout_override(self):
        self.conn.execute(
            """UPDATE contacts SET verify_result='无MX',
               verify_note='邮箱 MX 不可达，请更换有效联系人',
               verified_at='2026-09-01 00:00:00',email_mx=0
               WHERE id='CON-DEMO'""")
        self.conn.commit()
        self._mock_safety();self.addCleanup(self._stop_safety)
        with patch.object(EC,"check",return_value={
                "result":"通过","mx_status":"ok"}):
            ok=REM.auto_verify_stalled_official_mailboxes(self.conn,limit=1)
        self.assertEqual(ok["verified"],1)

    def test_owner_isolation_prevents_one_employee_rechecking_another(self):
        self.conn.execute(
            """INSERT INTO crm_users(id,username,display_name,role,status)
               VALUES('usr_iris','iris-synthetic','Iris Synthetic','sales','active')""")
        self.conn.execute("UPDATE customers SET owner_user_id='usr_iris' "
                          "WHERE id='CUS-DEMO'")
        self.conn.commit()
        with patch.object(WARM,"_verify_staged") as check:
            result=REM.auto_verify_stalled_official_mailboxes(
                self.conn,limit=2,owner_user_id="usr_alex")
        check.assert_not_called()
        self.assertEqual(result["checked"],0)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-DEMO'"
        ).fetchone()[0],"needs_human")

    def test_rechecked_none_stays_in_30day_cooldown_not_automatic_retries(self):
        self.conn.execute(
            """UPDATE contacts SET verify_result='无MX',email_mx=0,
               verify_note=?,verified_at=?
               WHERE id='CON-DEMO'""",
            (WARM.NO_MX_RECHECKED_NOTE,db.now_str()))
        self.conn.commit()
        with patch.object(WARM,"_verify_staged") as check:
            out=REM.auto_verify_stalled_official_mailboxes(self.conn,limit=1)
        check.assert_not_called()
        self.assertEqual(out["checked"],1)
        self.assertEqual(out["items"][0]["blocked"],"no_mx_cooldown")
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-DEMO'"
        ).fetchone()[0],"contact_verify_cooldown")
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-DEMO'"
        ).fetchone()[0],1)

    def test_real_bounce_cannot_be_resurrected_by_dns(self):
        self.conn.execute(
            """UPDATE contacts SET verify_result='无MX',
               verify_note='邮箱 MX 不可达，请更换有效联系人',
               verified_at='2026-09-01 00:00:00',email_mx=0
               WHERE id='CON-DEMO'""")
        self.conn.execute(
            """INSERT INTO email_bounces(id,customer_id,recipient,imap_folder,
                         imap_uid,match_status,created_at)
               VALUES('BOUNCE-DEMO','CUS-DEMO','info@syntheticpolymer.test',
                      'INBOX',1,'applied','2026-09-01 00:00:00')""")
        self.conn.commit()
        self._mock_safety();self.addCleanup(self._stop_safety)
        with patch.object(EC,"check") as check:
            res=REM.auto_verify_stalled_official_mailboxes(self.conn,limit=1)
        check.assert_not_called()
        self.assertEqual(res["verified"],0)
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-DEMO'").fetchone()[0],1)
        task=dict(self.conn.execute(
            "SELECT processing_state,policy_json FROM tasks WHERE id='TSK-DEMO'"
        ).fetchone())
        self.assertEqual(task["processing_state"],"research_paused_no_new_evidence")
        self.assertIn("retained_research_source_hash",task["policy_json"])
        self.assertEqual(REM.auto_verify_stalled_official_mailboxes(
            self.conn,limit=1)["checked"],0)
        overview=TASK_WORK.task_work_overview(conn=self.conn,limit=12)
        self.assertNotIn("TSK-DEMO",
            [item["task_id"] for item in overview.get("human",[])])

    def test_research_exhaustion_auto_pauses_without_assuming_email_permission(self):
        self.conn.execute(
            """UPDATE tasks SET policy_json=?,processing_state='needs_human',
               requires_approval=0
               WHERE id='TSK-DEMO'""",
            ('{"retained_agent_next_action":"exhausted_official_channels_review"}',))
        self.conn.commit()
        paused=REM.auto_pause_exhausted_contact_research(self.conn)
        self.assertEqual(paused["task_ids"],["TSK-DEMO"])
        task=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-DEMO'").fetchone())
        self.assertEqual(task["processing_state"],
                         "research_paused_no_new_evidence")
        self.assertEqual(task["attempt_index"],3)
        self.assertEqual(task["auto_policy"],"worker_evidence_watch")
        self.assertIn("retained_research_source_hash",task["policy_json"])
        self.assertEqual(REM.auto_pause_exhausted_contact_research(
            self.conn)["paused"],0)
        self.assertEqual(REM.resume_paused_on_source_change(
            self.conn)["resumed"],0)
        overview=TASK_WORK.task_work_overview(conn=self.conn,limit=12)
        self.assertNotIn("TSK-DEMO",
            [item["task_id"] for item in overview.get("human",[])])
        contact=self.conn.execute(
            "SELECT verify_result,is_do_not_send FROM contacts WHERE id='CON-DEMO'"
        ).fetchone()
        self.assertEqual(tuple(contact),("待核验",1))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_new_first_party_fact_reopens_scoped_worker_research(self):
        self.conn.execute(
            """UPDATE tasks SET policy_json=?,processing_state='needs_human',
               requires_approval=0
               WHERE id='TSK-DEMO'""",
            ('{"retained_agent_next_action":"exhausted_official_channels_review"}',))
        self.conn.execute(
            "UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-DEMO'")
        self.conn.commit()
        self.assertEqual(REM.auto_pause_exhausted_contact_research(
            self.conn,owner_user_id="usr_alex")["paused"],1)
        self.conn.execute(
            """UPDATE customers SET profile_md='New verified site application evidence'
               WHERE id='CUS-DEMO'""")
        self.conn.commit()
        self.assertEqual(REM.resume_paused_on_source_change(
            self.conn,owner_user_id="usr_iris")["resumed"],0)
        self.assertEqual(REM.resume_paused_on_source_change(
            self.conn,owner_user_id="usr_alex")["resumed"],1)
        task=self.conn.execute(
            "SELECT processing_state,attempt_index FROM tasks WHERE id='TSK-DEMO'"
        ).fetchone()
        self.assertEqual(tuple(task),("research_due",0))
        selected=SCHED.choose(
            self.conn,now=db.now_str(),limit=2,
            history_signals={},owner_user_id="usr_alex",
            task_types=(REM.CONTACT,))
        self.assertEqual([x["id"] for x in selected],["TSK-DEMO"])
        self.assertEqual(SCHED.choose(
            self.conn,now=db.now_str(),limit=2,
            history_signals={},owner_user_id="usr_iris",
            task_types=(REM.CONTACT,)),[])

    def test_non_exhausted_human_gate_is_not_auto_cleared(self):
        self.conn.execute(
            """UPDATE tasks SET policy_json=?,processing_state='needs_human',
               requires_approval=0
               WHERE id='TSK-DEMO'""",
            ('{"retained_agent_next_action":"manual_external_action"}',))
        self.conn.commit()
        self.assertEqual(REM.auto_pause_exhausted_contact_research(
            self.conn)["paused"],0)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-DEMO'"
        ).fetchone()[0],"needs_human")


class MultiEmployeeVerificationIsolationTests(unittest.TestCase):
    def test_multi_user_shadow_remains_commercial_readonly(self):
        fake_conn=SimpleNamespace(close=lambda:None)
        with (
            patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1",
                "CRM_LANJING_PROACTIVE_WORKERS_READY":"1"}),
            patch.object(ORC,"get_conn",return_value=fake_conn),
            patch.object(ORC.SCOPE,"active_company",return_value="LANJING"),
            patch.object(PERSONAL,"shadow_plan",return_value={"ok":True}),
            patch.object(ORC.LANJING_EXISTING_REMEDIATION,
                         "auto_verify_stalled_official_mailboxes",
                         return_value={"checked":1,"verified":0}) as verifier,
            patch.object(ORC.LANJING_EXISTING_REMEDIATION,
                         "auto_pause_exhausted_contact_research",
                         return_value={"paused":2}) as triage,
            patch.object(ORC.LANJING_EXISTING_REMEDIATION,
                         "run_batch",return_value={
                            "ok":True,"processed":0,"sent":False}) as researcher,
        ):
            result=ORC._step_general_task_worker(4)
        self.assertTrue(result["commercial_mutations_blocked"])
        self.assertFalse(result["approved"])
        self.assertFalse(result["sent"])
        self.assertEqual(result["alex_owned_official_email_verification"]["checked"],1)
        verifier.assert_called_once_with(
            fake_conn,limit=3,owner_user_id="usr_alex")
        triage.assert_called_once_with(
            fake_conn,limit=12,owner_user_id="usr_alex")
        researcher.assert_called_once_with(
            limit=1,owner_user_id="usr_alex",
            task_types=(ORC.LANJING_EXISTING_REMEDIATION.CONTACT,))
        self.assertEqual(result["alex_owned_exhausted_research_triage"]["paused"],2)


if __name__=="__main__":
    unittest.main()
