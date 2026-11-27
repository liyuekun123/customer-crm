"""Strictly offline, synthetic Provider evidence-gap recovery coverage."""
import datetime as dt
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import prospect_provider_evidence_recovery as GAP
import agent_work_service as AGENT

DOMAIN="asterpolymer.com"
PAGE="https://"+DOMAIN+"/"
CONTENT=("Aster Polymer Industries is a manufacturer of thermoplastic "
         "compounds and masterbatch formulations for industrial applications. " * 5)


class ProviderGapRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=os.path.join(self.temp.name,"crm.db")
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.dbpatch=patch.object(GAP,"get_conn",side_effect=lambda:db.get_conn(self.path))
        self.dbpatch.start();self.addCleanup(self.dbpatch.stop)
        self.companypatch=patch.object(GAP.SCOPE,"active_company",return_value="LANJING")
        self.companypatch.start();self.addCleanup(self.companypatch.stop)
        self._seed()

    def _seed(self):
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,company_type,
               buyer_fit,review_priority,discovery_status,
               contact_research_status,contact_research_outcome,
               next_contact_review_at,hold_reason,contact_research_attempts,
               created_at,updated_at)
               VALUES('PRO-GAP','Aster Polymer Industries','aster polymer industries',
               'Thailand','Thailand','confirmed',?,?,'manufacturer',
               'target_buyer',71,'on_hold','review_triaged','provider_retry',
               '2026-11-18 09:00:00',
               'Provider review triage 暂不可用：no_official_evidence',2,?,?)""",
            (PAGE,DOMAIN,stamp,stamp),
        )
        self.conn.commit()

    def _row(self):
        return dict(self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-GAP'"
        ).fetchone())

    def _count(self,name):
        return self.conn.execute("SELECT COUNT(*) FROM "+name).fetchone()[0]

    def test_offline_legacy_fix_does_not_unhold_or_touch_provider(self):
        with patch.object(AGENT.AIP,"classify_prospect",
                          side_effect=AssertionError("provider must not run")):
            before=self._row()
            out=GAP.reconcile(limit=8)
        self.assertEqual(out["processed"],1)
        self.assertEqual(out["provider_calls"],0)
        after=self._row()
        self.assertEqual(after["contact_research_outcome"],GAP.OUTCOME)
        for field in ("discovery_status","crm_customer_id","contact_research_attempts",
                      "next_contact_review_at","buyer_fit"):
            self.assertEqual(after[field],before[field])
        self.assertEqual(GAP.reconcile()["processed"],0)
        self.assertEqual(self._count("prospect_provider_gap_repairs"),1)
        self.assertEqual(self._count("customers"),0)
        self.assertEqual(self._count("email_outbox"),0)

    def test_one_approved_original_homepage_probed_on_scheduler_not_user(self):
        GAP.reconcile()
        visited=[]
        def fake_fetch(url):
            visited.append(url)
            return {"status":200,"text":CONTENT}
        out=GAP.probe(fetcher=fake_fetch)
        self.assertEqual(visited,[PAGE])
        self.assertEqual(out["new_official_pages"],1)
        self.assertEqual(out["provider_calls"],0)
        self.assertTrue(out["no_hold_release"])
        self.assertTrue(out["no_outbound"])
        self.assertEqual(GAP.probe(fetcher=fake_fetch)["processed"],0)
        self.assertEqual(visited,[PAGE])
        evidence=self.conn.execute(
            """SELECT evidence_type,provenance,source_url,metadata_json
               FROM prospect_evidence WHERE candidate_id='PRO-GAP'"""
        ).fetchone()
        self.assertEqual(evidence["evidence_type"],"website_page")
        self.assertEqual(evidence["provenance"],"provider_gap_homepage_recovery")
        self.assertEqual(evidence["source_url"],PAGE)
        self.assertIn('"purchase_proven": false',evidence["metadata_json"])
        self.assertEqual(self._row()["discovery_status"],"on_hold")
        self.assertEqual(self._row()["contact_research_attempts"],2)
        self.assertEqual(self._count("customers"),0)
        self.assertEqual(self._count("email_outbox"),0)

    def test_legacy_provider_fault_is_not_reclassified(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET hold_reason='Provider outage timeout 503' WHERE id='PRO-GAP'"
        );self.conn.commit()
        self.assertEqual(GAP.reconcile()["processed"],0)
        self.assertEqual(self._row()["contact_research_outcome"],"provider_retry")

    def test_original_page_already_exists_means_no_legacy_fix_or_probe(self):
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('E-OFFICIAL','PRO-GAP','website_page',?,?,?)""",
            (PAGE,CONTENT,stamp),
        );self.conn.commit()
        self.assertEqual(GAP.reconcile()["processed"],0)
        self.assertFalse(GAP._candidates(self.conn))

    def test_weak_derived_page_and_third_party_do_not_count(self):
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('E-FAKE','PRO-GAP','purchase_signal','https://reports.example/about',?,?)""",
            (CONTENT,stamp),
        );self.conn.commit()
        self.assertEqual(GAP.reconcile()["processed"],1)
        self.assertEqual(GAP.report(self.conn)["eligible_for_bounded_homepage_probe"],1)

    def test_block_private_or_cross_domain_origins(self):
        for website in ("http://"+DOMAIN+"/","https://127.0.0.1/",
                        "https://192.168.1.42/","https://"+DOMAIN+".evil.org/",
                        "https://"+DOMAIN+":8443/","https://user:password@"+DOMAIN+"/",
                        "https://localhost/"):
            with self.subTest(website=website):
                self.conn.execute(
                    "UPDATE prospect_candidates SET website=? WHERE id='PRO-GAP'",(website,),
                );self.conn.commit()
                self.assertFalse(GAP._homepage(self._row()))

    def test_invalid_page_or_challenge_not_saved(self):
        GAP.reconcile()
        for body in ("Hello","Access denied captcha challenge. "*30,
                     "Welcome to unrelated seller. "*20,
                     '{"products":"Aster Polymer Industries"}'):
            with self.subTest(body=body[:22]):
                out=GAP.probe(fetcher=lambda url:{"status":200,"text":body})
                self.assertEqual(out["new_official_pages"],0)
                self.assertEqual(self._count("customers"),0)
                self.assertEqual(self._count("email_outbox"),0)
                self.conn.execute("DELETE FROM prospect_provider_page_probes")
                self.conn.commit()

    def test_failure_reservation_limits_retries_and_scope(self):
        GAP.reconcile()
        calls=[]
        def failed(url):
            calls.append(url)
            raise TimeoutError("synthetic failure")
        first=GAP.probe(fetcher=failed)
        self.assertEqual(first["processed"],1)
        self.assertEqual(first["new_official_pages"],0)
        self.assertEqual(GAP.probe(fetcher=failed)["processed"],0)
        self.assertEqual(len(calls),1)
        with patch.object(GAP.SCOPE,"active_company",return_value="LUOKE"):
            self.assertEqual(GAP.reconcile()["processed"],0)
            self.assertEqual(GAP.probe(fetcher=failed)["processed"],0)

    def test_after_two_failed_original_probes_no_endless_monthly_retries(self):
        GAP.reconcile()
        self.conn.execute(GAP.PROBE_DDL)
        for i,days in enumerate((92,46),1):
            stamp=(dt.datetime.now()-dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            self.conn.execute(
                """INSERT INTO prospect_provider_page_probes(
                   id,candidate_id,source_url,status,created_at)
                   VALUES(?,?,?,'insufficient_original',?)""",
                ("PGP-SYNTH-"+str(i),"PRO-GAP",PAGE,stamp),
            )
        self.conn.commit()
        self.assertEqual(GAP._candidates(self.conn),[])
        self.conn.execute("DELETE FROM prospect_provider_page_probes WHERE id='PGP-SYNTH-2'")
        self.conn.commit()
        self.assertEqual([x["id"] for x in GAP._candidates(self.conn)],["PRO-GAP"])
        self.assertEqual(self._count("customers"),0)
        self.assertEqual(self._count("email_outbox"),0)

    def test_country_confirmed_first_without_more_probe_budget(self):
        GAP.reconcile()
        stamp=db.now_str()
        self.conn.execute(
            "UPDATE prospect_candidates SET country_validation_status='likely',"
            "review_priority=99 WHERE id='PRO-GAP'"
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,company_type,
               buyer_fit,review_priority,discovery_status,
               contact_research_outcome,created_at,updated_at)
               VALUES('PRO-READY','Orion Color Compounding Ltd',
               'orion color compounding ltd','Italy','Italy','confirmed',
               'https://orioncompounding.com/','orioncompounding.com',
               'manufacturer','target_buyer',45,'on_hold',?,?,?)""",
            (GAP.OUTCOME,stamp,stamp),
        )
        self.conn.commit()
        choices=GAP._candidates(self.conn)
        self.assertEqual([p["id"] for p in choices],["PRO-READY","PRO-GAP"])
        self.assertEqual(GAP.PROBE_DAILY_CAP,2)

    def test_new_original_resumes_only_its_obsolete_hold(self):
        GAP.reconcile()
        previous=(dt.datetime.now()-dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            "UPDATE prospect_candidates SET last_contact_research_at=? "
            "WHERE id='PRO-GAP'",(previous,),
        )
        self.conn.commit()
        out=GAP.probe(fetcher=lambda url:{"status":200,"text":CONTENT})
        self.assertEqual(out["new_official_pages"],1)
        self.assertEqual(len(GAP._original_ready(self.conn)),1)
        recovered=GAP.reassess_new_original(limit=1)
        self.assertEqual(recovered["processed"],1)
        self.assertEqual(recovered["website_requests"],0)
        self.assertTrue(recovered["no_outbound"])
        row=self._row()
        self.assertEqual(row["discovery_status"],"discovered")
        self.assertEqual(row["contact_research_outcome"],
                         "official_original_evidence_reassessment")
        self.assertEqual(row["contact_research_attempts"],2)
        self.assertEqual(row["last_contact_research_at"],previous)
        self.assertIsNone(row["next_contact_review_at"])
        self.assertEqual(GAP.reassess_new_original()["processed"],0)
        self.assertEqual(self._count("customers"),0)
        self.assertEqual(self._count("email_outbox"),0)
        self.assertEqual(self._count("whatsapp_outbox"),0)

    def test_new_page_does_not_bypass_country_or_older_evidence_hold(self):
        GAP.reconcile()
        self.conn.execute(
            "UPDATE prospect_candidates SET last_contact_research_at=? "
            "WHERE id='PRO-GAP'",(db.now_str(),),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('E-OLDER','PRO-GAP','website_page',?,?,?)""",
            (PAGE,CONTENT,"2026-10-01 08:00:00"),
        )
        self.conn.commit()
        self.assertEqual(GAP.reassess_new_original()["processed"],0)
        self.conn.execute(
            "UPDATE prospect_evidence SET created_at=? WHERE id='E-OLDER'",
            ((dt.datetime.now()+dt.timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET country_validation_status='likely' "
            "WHERE id='PRO-GAP'"
        )
        self.conn.commit()
        self.assertEqual(GAP.reassess_new_original()["processed"],0)
        self.assertEqual(self._row()["discovery_status"],"on_hold")

    def test_gap_router_classifies_separately_without_write(self):
        import prospect_held_evidence_gap as ROUTER
        with patch.object(ROUTER.SCOPE,"active_company",return_value="LANJING"):
            GAP.reconcile()
            self.assertEqual(ROUTER.classify(self.conn,self._row()),
                             "bounded_original_company_page")
            base=self._count("prospect_candidates")
            summary=ROUTER.report(self.conn)
            self.assertEqual(summary["held_candidates_scanned"],1)
            self.assertEqual(summary["counts"]["bounded_original_company_page"],1)
            self.assertEqual(self._count("prospect_candidates"),base)
            # After two failed official probes, avoid endless monthly retries.
            self.conn.execute(GAP.PROBE_DDL)
            for i,days in enumerate((70,40)):
                stamp=(dt.datetime.now()-dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
                self.conn.execute(
                    """INSERT INTO prospect_provider_page_probes(
                       id,candidate_id,source_url,status,created_at)
                       VALUES(?,?,?,'insufficient_original',?)""",
                    ("FAIL-"+str(i),"PRO-GAP",PAGE,stamp),
                )
            self.conn.commit()
            self.assertEqual(ROUTER.classify(self.conn,self._row()),
                             "original_probe_exhausted")

    def test_read_only_report_does_not_create_ledger_or_research(self):
        before=self._count("prospect_candidates")
        report=GAP.report(self.conn)
        self.assertEqual(report["legacy_misclassified_remaining"],1)
        self.assertEqual(report["official_page_probes"],0)
        self.assertEqual(self._count("prospect_candidates"),before)
        self.assertFalse(GAP._exists(self.conn,"prospect_provider_page_probes"))

    def test_agent_missing_original_defers_without_model_retry(self):
        with (patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
              patch.object(AGENT,"_prospect_items",return_value=[]),
              patch.object(AGENT.PWL,"candidate_lookup_candidates",return_value=[]),
              patch.object(AGENT.AIP,"classify_prospect",
                           side_effect=AssertionError("must not reach provider"))):
            result=AGENT._review_triage("PRO-GAP")
        self.assertEqual(result["outcome"],GAP.OUTCOME)
        self.assertEqual(result["state_after"],"deferred")
        self.assertFalse(result["created_outbox"])
        row=self._row()
        self.assertEqual(row["discovery_status"],"on_hold")
        self.assertEqual(row["contact_research_attempts"],2)
        self.assertEqual(self._count("customers"),0)
        self.assertEqual(self._count("email_outbox"),0)


if __name__=="__main__":
    unittest.main()
