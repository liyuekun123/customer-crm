"""QEV API integration and pre-provider fail-closed tests; no live HTTP."""
import os
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import quickemailverification_service as QEV


class QEVServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=str(Path(self.tmp.name)/"qev_test.db")
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        QEV.ensure_schema(self.conn)
        self.conn.commit()
        self.addCleanup(self.conn.close)
        self.env=patch.dict(os.environ,{
            "CRM_QEV_REQUIRE_BEFORE_AI":"1",
            "CRM_QEV_API_KEY":"unit-test-secret-not-real"},clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.scope=patch("company_runtime_scope.active_company",
                         return_value="LANJING")
        self.scope.start()
        self.addCleanup(self.scope.stop)
        self.selected_db=patch("company_runtime_scope.selected_db",
                               return_value=self.path)
        self.selected_db.start()
        self.addCleanup(self.selected_db.stop)
        self.db=patch("db.get_conn",side_effect=self._connect)
        self.db.start()
        self.addCleanup(self.db.stop)
        # No synthetic fixture is allowed to trigger external DNS. Specific
        # MX-failure tests override this resolver with their own evidence.
        self.mx_patcher=patch.object(QEV,"_mx_lookup",return_value=("ok",2))
        self.mx=self.mx_patcher.start()
        self.addCleanup(self.mx_patcher.stop)

    def _connect(self):
        c=sqlite3.connect(self.path,timeout=5)
        c.row_factory=sqlite3.Row
        return c

    def _queue(self,email):
        result=QEV.gate(self.conn,email,customer_id="CUS-SYN",
                        contact_id="CT-SYN",lane="initial")
        self.conn.commit()
        return result

    def _run(self,body,email="buyer@example.com"):
        hits=[]
        def stub(addr,key):
            hits.append((addr,key))
            return {**body,"email":addr}
        outcome=QEV.run_background(limit=3,transport=stub)
        return outcome,hits

    def _body(self,*,verdict="valid",safe=True,accept_all=False,
              disposable=False):
        return {
            "success":"true","result":verdict,
            "reason":"accepted_email" if verdict=="valid" else "rejected_email",
            "safe_to_send":str(safe).lower(),
            "accept_all":str(accept_all).lower(),
            "disposable":str(disposable).lower(),
            "role":"false","did_you_mean":""}

    def test_valid_exact_address_allows_ai_only_after_independent_worker(self):
        first=self._queue("Buyer@Example.com")
        self.assertFalse(first["allowed"])
        self.assertEqual(first["reason"],"qev_verification_pending")
        self.assertEqual(QEV.status_snapshot(self.conn)["counts"]["queued"],1)
        result,hits=self._run(self._body())
        self.assertEqual(result["verified"],1)
        self.assertEqual(hits,[("buyer@example.com",
                                "unit-test-secret-not-real")])
        self.assertTrue(self._queue("buyer@example.com")["allowed"])
        self.assertEqual(QEV.status_snapshot(self.conn)["api_calls_today"],1)
        repeat,hits2=self._run(self._body())
        self.assertEqual(repeat["verified"],0)
        self.assertEqual(hits2,[])
        # Changing the recipient is NOT covered by a domain-wide verdict.
        self.assertFalse(self._queue("other@example.com")["allowed"])

    def test_user_selected_new_person_can_verify_only_that_address(self):
        self._queue("older@example.com")
        self._queue("requested@example.com")
        checked=[]
        result=QEV.run_background(
            limit=1,only_email="requested@example.com",
            transport=lambda addr,key: (
                checked.append(addr) or
                {**self._body(),"email":addr}))
        self.assertEqual(result["api_calls"],1)
        self.assertEqual(checked,["requested@example.com"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM crm_qev_verifications "
            "WHERE email='older@example.com'").fetchone()[0],"queued")
        self.assertTrue(self._queue("requested@example.com")["allowed"])

    def test_invalid_unknown_catchall_or_unsafe_can_never_pass_gate(self):
        cases=[
            ("blocked",self._body(verdict="invalid")),
            ("uncertain",self._body(verdict="unknown",safe=False)),
            ("uncertain",self._body(accept_all=True)),
            ("uncertain",self._body(safe=False)),
            ("uncertain",self._body(disposable=True)),
        ]
        for idx,(expected,payload) in enumerate(cases):
            with self.subTest(idx=idx):
                addr=f"bad{idx}@example.test"
                self._queue(addr)
                result,_=self._run(payload)
                self.assertEqual(result[expected],1)
                gate=self._queue(addr)
                self.assertFalse(gate["allowed"])
                self.assertEqual(gate["reason"],"qev_"+expected)
        self.assertEqual(QEV.status_snapshot(self.conn)["api_calls_today"],5)
        self.assertFalse(self._queue("bad@")["allowed"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM crm_qev_verifications"
                              ).fetchone()[0],5)

    def test_wrong_returned_address_is_never_accepted(self):
        self._queue("buyer@example.com")
        r=QEV.run_background(
            transport=lambda addr,key:{
                **self._body(),"email":"other@example.com"},limit=1)
        self.assertEqual(r["retry"],1)
        self.assertFalse(self._queue("buyer@example.com")["allowed"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM crm_qev_verifications"
        ).fetchone()[0],"retry")

    def test_missing_key_returns_pending_no_network_no_ai(self):
        os.environ.pop("CRM_QEV_API_KEY",None)
        first=self._queue("buyer@example.com")
        self.assertEqual(first["reason"],"qev_api_key_missing")
        self.assertFalse(QEV.status_snapshot(self.conn)["key_configured"])
        outcome=QEV.run_background(
            transport=lambda *_:self.fail("network with no key"))
        self.assertFalse(outcome["key_configured"])
        self.assertEqual(outcome["verified"],0)
        self.assertEqual(QEV.status_snapshot(self.conn)["api_calls_today"],0)

    def test_network_errors_and_api_secret_never_enter_audit(self):
        self._queue("buyer@example.com")
        def broken(addr,key):
            raise RuntimeError("https://host/?apikey="+key)
        outcome=QEV.run_background(transport=broken)
        self.assertEqual(outcome["retry"],1)
        text="|".join(str(x) for x in self.conn.execute(
            "SELECT * FROM crm_qev_api_audit"))
        self.assertNotIn("unit-test-secret-not-real",text)
        self.assertEqual(self.conn.execute(
            "SELECT last_error FROM crm_qev_verifications"
            ).fetchone()[0],"provider_exception")

    def test_daily_cap_leaves_queued_address_untouched(self):
        self._queue("buyer@example.com")
        date=QEV._now().strftime("%Y-%m-%d")+" 09:00:00"
        self.conn.executemany(
            """INSERT INTO crm_qev_api_audit(email,requested_at,result)
               VALUES('other@example.test',?,'passed')""",
            [(date,)]*QEV.MAX_CALLS_PER_DAY)
        self.conn.commit()
        outcome=QEV.run_background(
            transport=lambda *_:self.fail("quota exceeded"))
        self.assertEqual(outcome["verified"],0)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM crm_qev_verifications"
        ).fetchone()[0],"queued")

    def test_provider_boundary_rejects_missing_and_unverified_recipient(self):
        with self.assertRaisesRegex(QEV.VerificationBlocked,
                                    "qev_provider_recipient_unresolved"):
            QEV.require_provider_context(
                "generate_initial_outreach_v1",{"contact":{}})
        with self.assertRaisesRegex(QEV.VerificationBlocked,
                                    "qev_provider_verification_not_passed"):
            QEV.require_provider_context(
                "generate_customer_followup_v1",
                {"contact":{"email":"buyer@example.com"}})
        self._queue("buyer@example.com")
        self._run(self._body())
        QEV.require_provider_context(
            "generate_customer_followup_v1",
            {"contact":{"email":"buyer@example.com"}})
        # An unrelated prospect research AI call does not require a
        # deliverability check; no email draft is produced by that task.
        QEV.require_provider_context("research_prospect_business_v2",{})

    def test_both_paid_provider_transports_block_before_any_ai_inference(self):
        import email_ai_provider as AIP
        context={"customer":{"id":"CUS-SYN"},
                 "contact":{"id":"CT-SYN","email":"buyer@example.com"}}
        self._queue("buyer@example.com")
        with patch.object(AIP,"require_provider_enabled",
                          side_effect=AssertionError("AI ran before QEV")):
            with self.assertRaisesRegex(QEV.VerificationBlocked,
                                        "qev_provider_verification_not_passed"):
                AIP._codex_request("generate_initial_outreach_v1",
                                   "synthetic",context)
            with self.assertRaisesRegex(QEV.VerificationBlocked,
                                        "qev_provider_verification_not_passed"):
                AIP._http_request("generate_customer_followup_v1",
                                  "synthetic",context)
        self._run(self._body())
        # A valid cached verdict passes QEV and reaches (only) the mocked
        # downstream invocation; never makes an external LLM request in test.
        with patch.object(AIP,"require_provider_enabled",
                          side_effect=AssertionError("QEV passed; provider reached")):
            with self.assertRaisesRegex(AssertionError,"QEV passed"):
                AIP._codex_request("generate_initial_outreach_v1",
                                   "synthetic",context)
            with self.assertRaisesRegex(AssertionError,"QEV passed"):
                AIP._http_request("generate_customer_followup_v1",
                                  "synthetic",context)

    def test_transport_boundary_does_not_write_during_an_active_ai_transaction(self):
        self._queue("buyer@example.com")
        self._run(self._body())
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            # Another connection can read cached proof without attempting
            # to INSERT/CREATE while an upstream sales writer owns a lock.
            QEV.require_provider_context("generate_customer_followup_v1",
                                         {"contact":{"email":"buyer@example.com"}})
        finally:
            self.conn.rollback()

    def test_no_mx_does_not_consume_any_api_credit_or_ban_contact(self):
        self.mx.return_value=("none",0)
        self._queue("buyer@unroutable.test")
        outcome=QEV.run_background(limit=1,transport=lambda *_:
            self.fail("QEV must never run without MX"))
        self.assertEqual(outcome["mx_blocked"],1)
        self.assertEqual(outcome["api_calls"],0)
        self.assertEqual(QEV.status_snapshot(self.conn)["api_calls_today"],0)
        self.assertEqual(QEV.status_snapshot(self.conn)["mx_rejected_before_api_today"],1)
        row=self.conn.execute(
            "SELECT status,reason FROM crm_qev_verifications WHERE email=?",
            ("buyer@unroutable.test",)).fetchone()
        self.assertEqual(dict(row),{"status":"mx_blocked",
                                   "reason":"mx_no_mail_exchange"})
        self.assertEqual(self._queue("buyer@unroutable.test")["reason"],
                         "qev_mx_blocked")

    def test_dns_servfail_timeout_is_retried_not_false_invalid(self):
        for domain in ("unstable.test","temporarilydown.test"):
            with self.subTest(domain=domain):
                addr="contact@"+domain
                self._queue(addr)
                self.mx.side_effect=TimeoutError("synthetic resolver timed out")
                result=QEV.run_background(
                    limit=1,transport=lambda *_:self.fail("QEV must be skipped"))
                self.assertEqual(result["mx_retry"],1)
                self.assertEqual(result["api_calls"],0)
                self.assertEqual(self._queue(addr)["reason"],"qev_mx_retry")
                self.mx.side_effect=None
        self.assertEqual(QEV.status_snapshot(self.conn)["api_calls_today"],0)

    def test_mx_domain_cache_shared_across_distinct_addresses(self):
        self._queue("a@same.test")
        self._queue("b@same.test")
        outcome=QEV.run_background(
            limit=2,transport=lambda addr,key:{**self._body(),"email":addr})
        self.assertEqual(outcome["verified"],2)
        self.assertEqual(outcome["api_calls"],2)
        self.mx.assert_called_once()
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM crm_qev_mx_domains"
        ).fetchone()[0],1)
        sources=[r[0] for r in self.conn.execute(
            "SELECT source FROM crm_qev_mx_audit ORDER BY id")]
        self.assertEqual(sources,["dns","cached"])

    def test_one_failed_mx_skips_provider_and_next_good_mx_uses_one_credit(self):
        self._queue("first@dead.test")
        self._queue("second@good.test")
        def mx_by_domain(email):
            if email.endswith("@dead.test"):
                return "none",0
            return "ok",2
        self.mx.side_effect=mx_by_domain
        called=[]
        def fake_qev(addr,key):
            called.append(addr)
            return {**self._body(),"email":addr}
        result=QEV.run_background(limit=2,transport=fake_qev)
        self.assertEqual(result["mx_blocked"],1)
        self.assertEqual(result["verified"],1)
        self.assertEqual(result["api_calls"],1)
        self.assertEqual(called,["second@good.test"])

    def test_mx_dns_actual_canonical_checker_requires_proof(self):
        import emailcheck as EC
        self.mx_patcher.stop()
        with patch.object(EC,"check",return_value={
                "syntax_ok":True,"is_placeholder":False,
                "mx_status":"none","mx_records":[],"result":"无MX"}):
            self.assertEqual(QEV._mx_lookup("user@example.test"),("none",0))
        with patch.object(EC,"check",return_value={
                "syntax_ok":True,"is_placeholder":False,
                "mx_status":"error","mx_records":[],"result":"待核验"}):
            self.assertEqual(QEV._mx_lookup("user@example.test"),("error",0))
        with patch.object(EC,"check",return_value={
                "syntax_ok":True,"is_placeholder":False,
                "mx_status":"ok","mx_records":["mx.example.test"],
                "result":"通过"}):
            self.assertEqual(QEV._mx_lookup("user@example.test"),("ok",1))
        with patch.object(EC,"check",return_value={
                "syntax_ok":True,"is_placeholder":False,
                "mx_status":"ok","mx_records":[],
                "result":"通过"}):
            self.assertEqual(QEV._mx_lookup("user@example.test"),("error",0))

    def test_mx_ok_without_record_is_not_good_enough_to_spend(self):
        self.mx.return_value=("ok",0)
        self._queue("buyer@missing-mx-target.test")
        out=QEV.run_background(limit=1,transport=lambda *_:
                               self.fail("paid provider called without MX host"))
        self.assertEqual(out["mx_retry"],1)
        self.assertEqual(out["api_calls"],0)
        self.assertEqual(QEV.status_snapshot(self.conn)["api_calls_today"],0)



    def test_evidence_supported_valid_risk_passes_both_gates(self):
        import db
        db.init_db(self.conn)
        self.conn.execute("INSERT INTO customers(id,name,domain,status) VALUES('CUS-Q','Fictional Polymer','example.com','待开发')")
        self.conn.execute("""INSERT INTO contacts(id,customer_id,name,role,email,email_type,source,notes,verify_result,email_mx,verified_at)
            VALUES('CON-Q','CUS-Q','Jane Smith','Procurement Manager','jane@example.com','named',
            'Agent官网研究:https://example.com/contact','页面摘录：Jane Smith jane@example.com','通过',1,'2026-11-25')""")
        self.conn.commit()
        self._queue("jane@example.com")
        self._run(self._body(safe=False,accept_all=True))
        assessment=QEV.gate(self.conn,"jane@example.com",customer_id="CUS-Q",contact_id="CON-Q")
        self.assertTrue(assessment["allowed"])
        self.assertEqual(assessment["risk_level"],"evidence_supported")
        self.assertEqual(assessment["verdict"],"valid")
        QEV.require_provider_context("generate_initial_outreach_v1",{
            "customer":{"id":"CUS-Q"},"contact":{"id":"CON-Q","email":"jane@example.com"}})
        self.assertFalse(QEV.gate(self.conn,"jane@example.com",customer_id="CUS-Q",contact_id="CON-WRONG")["allowed"])
        self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-Q'")
        self.assertFalse(QEV.gate(self.conn,"jane@example.com",customer_id="CUS-Q",contact_id="CON-Q")["allowed"])
        self.conn.commit()

    def test_linked_official_source_reused_without_duplicate_paid_verification(self):
        import db
        db.init_db(self.conn)
        self.conn.execute("""INSERT INTO customers(id,name,domain,status,source_primary,source_ref)
            VALUES('CUS-Q','Fictional Polymer','example.com','待开发','Prospect Discovery','PRO-Q')""")
        self.conn.execute("""INSERT INTO prospect_candidates
            (id,company_name,normalized_name,domain,discovery_status,crm_customer_id,created_at,updated_at)
            VALUES('PRO-Q','Fictional Polymer','fictional polymer','example.com','promoted_to_crm','CUS-Q','2026-11-25','2026-11-25')""")
        self.conn.execute("""INSERT INTO prospect_contacts
            (id,candidate_id,role_type,email,source_type,source_url,source_text,confidence,verification_status,created_at,updated_at)
            VALUES('PCO-Q','PRO-Q','general','info@example.com','company_homepage','https://example.com/contact','Contact us: info@example.com',0.7,'accepted','2026-11-25','2026-11-25')""")
        self.conn.execute("""INSERT INTO contacts(id,customer_id,email,email_type,source,notes,verify_result,email_mx,verified_at)
            VALUES('CON-Q','CUS-Q','info@example.com','general','Prospect Discovery / company_homepage',
                   'Prospect PRO-Q / contact PCO-Q / https://example.com/contact','通过',1,'2026-11-25')""")
        self.conn.commit()
        self._queue("info@example.com")
        self._run({**self._body(safe=False),"role":"true"},email="info@example.com")
        def gate():return QEV.gate(self.conn,"info@example.com",customer_id="CUS-Q",contact_id="CON-Q")
        self.assertTrue(gate()["allowed"])
        self.assertEqual(gate()["evidence"],"official_exact_address")
        self.conn.execute("UPDATE prospect_contacts SET source_url='https://unrelated.test/contact'")
        self.assertFalse(gate()["allowed"])
        self.conn.execute("UPDATE prospect_contacts SET source_url='https://example.com/contact',source_text='wrong-info@example.com'")
        self.assertFalse(gate()["allowed"])
        self.conn.execute("UPDATE prospect_contacts SET source_text='Contact us: info@example.com',verification_status='rejected'")
        self.assertFalse(gate()["allowed"])
        self.conn.execute("UPDATE prospect_contacts SET verification_status='accepted'")
        self.conn.execute("UPDATE contacts SET notes='unlinked source'")
        self.assertFalse(gate()["allowed"])
        self.assertEqual(QEV.status_snapshot(self.conn)["api_calls_today"],1)

    def test_role_mailbox_raw_flag_is_not_business_role(self):
        import db
        import sales_recipient_policy as S
        db.init_db(self.conn)
        self.conn.execute("INSERT INTO customers(id,name,domain,status) VALUES('CUS-Q','Fictional Polymer','example.com','待开发')")
        for cid,local,role in [("CON-B","purchase","Purchasing"),("CON-S","sales","Sales")]:
            addr=local+"@example.com"
            self.conn.execute("""INSERT INTO contacts(id,customer_id,role,email,email_type,source,notes,verify_result,email_mx,verified_at)
                VALUES(?,'CUS-Q',?,?,'department','Agent官网研究:https://example.com/contact',?,'通过',1,'2026-11-25')""",
                (cid,role,addr,"页面摘录："+addr))
        self.conn.commit()
        for local in ("purchase","sales"):
            self._queue(local+"@example.com")
            self._run({**self._body(safe=False),"role":"true"},email=local+"@example.com")
        for cid,local in (("CON-B","purchase"),("CON-S","sales")):
            self.assertTrue(QEV.gate(self.conn,local+"@example.com",customer_id="CUS-Q",contact_id=cid)["allowed"])
        self.assertFalse(S.errors(self.conn,{"customer_id":"CUS-Q","to_addr":"purchase@example.com"}))
        self.assertTrue(S.errors(self.conn,{"customer_id":"CUS-Q","to_addr":"sales@example.com","in_reply_to":"<sent@example.com>"}))

    def test_per_attempt_results_do_not_change_when_cache_changes(self):
        self._queue("buyer@example.com")
        self._run(self._body(safe=False,accept_all=True))
        s=QEV.status_snapshot(self.conn)
        self.assertEqual(s["today_results"]["valid"],1)
        self.assertEqual(s["today_results"]["valid_risk"],1)
        self.assertEqual(s["today_results"]["invalid"],0)
        self.conn.execute("UPDATE crm_qev_verifications SET status='blocked',verdict='invalid' WHERE email='buyer@example.com'")
        s=QEV.status_snapshot(self.conn)
        self.assertEqual(s["today_results"]["valid"],1)
        self.assertEqual(s["counts"]["blocked"],1)
        ev=dict(self.conn.execute("SELECT * FROM crm_qev_api_evidence").fetchone())
        self.assertEqual((ev["provider_verdict"],ev["safe_to_send"],ev["accept_all"]),("valid",0,1))
        self.assertEqual(self.conn.execute("SELECT status_code FROM crm_qev_api_audit").fetchone()[0],200)

    def test_timeout_separate_from_unknown_and_invalid(self):
        self._queue("buyer@example.com")
        def timeout(addr,key):raise TimeoutError()
        QEV.run_background(limit=1,transport=timeout)
        s=QEV.status_snapshot(self.conn)
        self.assertEqual(s["api_calls_today"],1)
        self.assertEqual(s["today_results"]["technical_failure"],1)
        self.assertEqual(s["today_results"]["unknown"],0)
        self.assertEqual(s["today_results"]["invalid"],0)
        e=dict(self.conn.execute("SELECT * FROM crm_qev_api_evidence").fetchone())
        self.assertIsNone(e["provider_verdict"])
        self.assertEqual(e["technical_error"],"api_timeout")

    def test_historical_call_counts_not_mixed_with_today(self):
        old=(QEV._now()-timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute("INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES('old@example.com',?,'passed')",(old,))
        self.conn.execute("INSERT INTO crm_qev_verifications(email,status,verdict,updated_at) VALUES('old@example.com','passed','valid',?)",(old,))
        self._queue("buyer@example.com")
        self._run(self._body())
        s=QEV.status_snapshot(self.conn)
        self.assertEqual(s["api_calls_today"],1)
        self.assertEqual(s["today_results"]["valid"],1)
        self.assertEqual(s["counts"]["passed"],2)

    def test_completed_results_never_auto_repeat_after_old_ttl(self):
        for verdict in ("valid","invalid","unknown"):
            addr=verdict+"@example.com"
            self._queue(addr)
            self._run(self._body(verdict=verdict),email=addr)
            self.conn.execute("UPDATE crm_qev_verifications SET valid_until='2000-01-01 00:00:00' WHERE email=?",(addr,))
            self.conn.commit()
            got=self._queue(addr.upper())
            self.assertEqual(got["allowed"],verdict=="valid")
            result,hits=self._run(self._body(),email=addr)
            self.assertEqual(hits,[])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM crm_qev_api_audit").fetchone()[0],3)

    def test_timeout_retries_after_delay_and_valid_result_stops(self):
        self._queue("buyer@example.com")
        now=QEV._now()
        def timeout(addr,key):raise TimeoutError()
        with patch.object(QEV,'_now',return_value=now):
            QEV.run_background(limit=1,transport=timeout)
            self.assertEqual(self._queue("buyer@example.com")["reason"],"qev_verification_pending")
            self.assertEqual(self._run(self._body())[1],[])
            # Changing mutable due_at cannot bypass immutable audit delay.
            self.conn.execute("UPDATE crm_qev_verifications SET next_due_at='2000-01-01 00:00:00'")
            self.conn.commit()
            self.assertEqual(self._run(self._body())[1],[])
        with patch.object(QEV,'_now',return_value=now+timedelta(minutes=15,seconds=1)):
            result,hits=self._run(self._body())
            self.assertEqual(len(hits),1)
            self.assertEqual(result['verified'],1)
            self.assertTrue(self._queue('buyer@example.com')['allowed'])
            self.assertEqual(self._run(self._body())[1],[])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM crm_qev_api_audit').fetchone()[0],2)

    def test_three_technical_failures_terminal_without_false_invalid(self):
        self._queue('buyer@example.com')
        now=QEV._now()
        def timeout(addr,key):raise TimeoutError()
        for i in range(3):
            with patch.object(QEV,'_now',return_value=now+timedelta(minutes=16*i)):
                self.assertEqual(QEV.run_background(limit=3,transport=timeout)['api_calls'],1)
        with patch.object(QEV,'_now',return_value=now+timedelta(hours=2)):
            self.assertEqual(self._queue('buyer@example.com')['reason'],'qev_attempt_recorded_manual_review')
            self.assertEqual(self._run(self._body())[1],[])
        self.assertFalse(QEV.explicitly_invalid(self.conn,'buyer@example.com'))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM crm_qev_api_audit').fetchone()[0],3)

    def test_inflight_and_unclassified_failure_never_replayed(self):
        self._queue('buyer@example.com')
        self.conn.execute("INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES('buyer@example.com','2000-01-01 00:00:00','in_flight')")
        self.conn.commit()
        self.assertEqual(self._run(self._body())[1],[])
        self.assertEqual(self._queue('buyer@example.com')['reason'],'qev_attempt_recorded_manual_review')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM crm_qev_api_audit').fetchone()[0],1)

    def test_low_credit_pauses_global_queue_until_next_day(self):
        import urllib.error
        self._queue('buyer@example.com');self._queue('other@example.com')
        now=QEV._now()
        def quota(addr,key):raise urllib.error.HTTPError('https://example.invalid',402,'quota',{},None)
        with patch.object(QEV,'_now',return_value=now):
            self.assertEqual(QEV.run_background(limit=4,transport=quota)['api_calls'],1)
            self.assertEqual(self._run(self._body())[1],[])
            self.assertEqual(QEV.attempt_policy(self.conn,'buyer@example.com')['technical_attempts'],0)
        with patch.object(QEV,'_now',return_value=now+timedelta(days=1,minutes=6)):
            self.assertEqual(len(self._run(self._body())[1]),2)

    def test_cross_context_cache_is_one_address(self):
        for cid in ("CUS-1","CUS-2","CUS-3"):
            QEV.gate(self.conn,"Buyer@EXAMPLE.COM",customer_id=cid,contact_id="CON-"+cid,lane="followup")
        self.conn.commit()
        result,hits=self._run(self._body())
        self.assertEqual(len(hits),1)
        for cid in ("CUS-1","CUS-2","CUS-3"):
            self.assertTrue(QEV.gate(self.conn,"buyer@example.com",customer_id=cid,lane="rewrite")["allowed"])
        self.assertEqual(self._run(self._body())[1],[])

if __name__=="__main__":
    unittest.main()
