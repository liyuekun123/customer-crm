"""M7-03: synthetic official-language category and false-positive guards."""
import json
import datetime as dt
from zoneinfo import ZoneInfo
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import customer_intake as INTAKE
import lanjing_intake_research_service as WORKER
import lanjing_intake_progress_service as PROGRESS
import prospect_website_research as WEBSITE


class OfficialCategoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m703_fake_official_")
        self.path=str(Path(self.tmp.name)/"fictional.sqlite")
        with self.db() as conn:
            db.init_db(conn)
            self.cid=INTAKE.submit(conn,INTAKE.cleaned(INTAKE.Lead(
                company_name="Fictional Advanced Materials Ltd",
                website="https://synthetic-materials.example",country="Turkey"
            )),owner="usr_alex",source="manual_quick",direct=True)["customer_id"]
            conn.commit()
        self.conn_patch=patch.object(WORKER,"get_conn",lambda:db.get_conn(self.path))
        self.co_patch=patch.object(WORKER.SCOPE,"active_company",return_value="LANJING")
        self.conn_patch.start();self.co_patch.start()

    def tearDown(self):
        self.co_patch.stop();self.conn_patch.stop();self.tmp.cleanup()

    def db(self):
        return db.get_conn(self.path)

    def researched(self, text, *, company_type=None, keywords=None):
        def fetch(site,catalog):
            return {
                "website":"https://synthetic-materials.example",
                "pages":[{"url":"https://synthetic-materials.example/about","text":text}],
                "company_type":company_type,"application_keywords":keywords or [],
                "contacts":[],"matches":[],"errors":[],
                "contact_research_status":"no_contact_found",
            }
        result=WORKER.run_once(research_fn=fetch)
        self.assertEqual(result["action"],"researched")
        return self.progress()

    def progress(self):
        with self.db() as c:
            return PROGRESS.project(c,self.cid)

    def test_queue_due_is_same_clock_even_if_wall_clock_rolls_forward(self):
        current=dt.datetime(2026,11,3,8,0,0,tzinfo=ZoneInfo("Asia/Shanghai"))
        def fetched(site,catalog):
            return {
                "website":"https://synthetic-materials.example",
                "pages":[{"url":"https://synthetic-materials.example/about",
                          "text":"Synthetic technical plastics research"}],
                "company_type":None,"application_keywords":[],
                "contacts":[],"matches":[],"errors":[],
                "contact_research_status":"no_contact_found"
            }
        with patch.object(WORKER,"now_str",return_value="2026-11-03 08:00:01"):
            result=WORKER.run_once(current=current,research_fn=fetched)
        self.assertEqual(result["action"],"researched")
        with self.db() as c:
            job=c.execute("SELECT status,attempts FROM crm_intake_research_jobs"
                          ).fetchone()
            self.assertEqual(tuple(job),("done",1))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_german_technical_plastic_production_with_official_url(self):
        d=self.researched("Unsere Firma produziert spezielle technische Kunststoffe für Kunden.")
        self.assertTrue(d["stages"][1]["done"])
        self.assertTrue(d["stages"][2]["done"])
        self.assertFalse(d["stages"][4]["done"])
        self.assertTrue(d["technical_hold"])
        self.assertFalse(d["ready_for_outreach"])

    def test_turkish_engineering_plastic_compound_from_official_page(self):
        d=self.researched("Mühendislik Plastikleri ve Compound; plastik çözümleri")
        self.assertTrue(d["stages"][2]["done"])
        self.assertFalse(d["ready_for_outreach"])

    def test_compounder_from_verified_own_domain_not_specific_sku(self):
        d=self.researched("Fictional firm has polymer compounding",company_type="compounder",keywords=["ABS"])
        self.assertTrue(d["stages"][2]["done"])
        self.assertFalse(d["stages"][3]["done"])
        self.assertFalse(d["ready_for_outreach"])

    def test_hydraulics_site_with_abs_hips_no_first_touch_evidence(self):
        d=self.researched("Hydraulic equipment valves pneumatic cylinders. ABS HIPS.")
        self.assertFalse(d["stages"][2]["done"])
        self.assertTrue(d["technical_hold"])

    def test_third_party_url_or_mismatched_job_cannot_qualify(self):
        report=("【新客户接入官网研究 · 自动生成】\n"
                "任务：IRJ-FAKE；完成时间：2026-11-03；研究状态：done\n"
                "官网来源摘要（原文截取，非采购结论）：\n"
                "- https://supplier.invalid/about： Mühendislik Plastikleri ve Compound\n"
                "联系人：新增待核验候选 0 个")
        self.assertEqual(PROGRESS.first_party_report_category(
            report,"synthetic-materials.example","IRJ-FAKE"),"")
        self.assertEqual(PROGRESS.first_party_report_category(
            report.replace("supplier.invalid","synthetic-materials.example"),
            "synthetic-materials.example","IRJ-OTHER"),"")
        self.assertEqual(PROGRESS.first_party_report_category(
            "Mühendislik Plastikleri ve Compound","synthetic-materials.example","IRJ-FAKE"),"")

    def test_lone_generic_manufacturer_or_abs_does_not_qualify(self):
        d=self.researched("We are a manufacturer and supplier of ABS products.")
        self.assertFalse(d["stages"][2]["done"])

    def test_latin_keywords_are_whole_tokens_cjk_is_intentional_substring(self):
        self.assertFalse(WEBSITE._application_keyword_found("ABS","absolute quality"))
        self.assertFalse(WEBSITE._application_keyword_found("PE","people first"))
        self.assertFalse(WEBSITE._application_keyword_found("PP","apply now"))
        self.assertTrue(WEBSITE._application_keyword_found("ABS","ABS resins"))
        self.assertTrue(WEBSITE._application_keyword_found("PP","PP/PE film"))
        self.assertTrue(WEBSITE._application_keyword_found("PP","PP母粒"))
        self.assertTrue(WEBSITE._application_keyword_found("ABS","ABS改性"))
        self.assertTrue(WEBSITE._application_keyword_found("塑料","工程塑料改性"))


if __name__=="__main__":
    unittest.main()
