"""Retained AI commercial fit must be grounded and never authorize outreach."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import db
import lanjing_retained_ai_fit_service as F
import lanjing_verified_research_outreach_service as O

URL="https://synthetic-masterbatch.test/products"
EXCERPT=("Our factory produces plastic masterbatch and compounding materials "
         "for polyethylene and polypropylene processing. We also source "
         "raw material additives from specialist international suppliers.")

class RetainedAIFitTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=str(Path(self.temp.name)/"crm.db")
        con=sqlite3.connect(self.path)
        con.row_factory=sqlite3.Row
        db.init_db(con)
        con.execute("""INSERT INTO customers(
           id,name,domain,country,customer_type,status,excluded,created_at,updated_at)
           VALUES('CUS-9900','Synthetic Masterbatch','synthetic-masterbatch.test',
                  'Germany','polymer compounder','待开发',0,
                  '2026-10-27 10:00:00','2026-10-27 10:00:00')""")
        con.execute("""INSERT INTO contacts(
           id,customer_id,email,source,verify_result,email_mx,verified_at,
           is_do_not_send,role_class)
           VALUES('CON-9900','CUS-9900','purchasing@synthetic-masterbatch.test',
                  'LUOKE_SAVED_CONTACT:CON-111','通过',1,
                  '2026-10-27 11:00:00',0,'采购')""")
        con.execute("""CREATE TABLE IF NOT EXISTS
          lanjing_retained_product_evidence(
            evidence_id TEXT PRIMARY KEY,customer_id TEXT NOT NULL,
            source_url TEXT NOT NULL,category TEXT NOT NULL,product_code TEXT,
            match_type TEXT NOT NULL,confidence TEXT NOT NULL,
            excerpt TEXT NOT NULL,observed_at TEXT NOT NULL,version TEXT NOT NULL)""")
        con.execute("""INSERT INTO lanjing_retained_product_evidence
           VALUES('EV-TEST','CUS-9900',?,'Polymer Additives',NULL,
                  'category_application_overlap','category_fit_for_review_only',
                  ?,'2026-10-27 11:00:00','test')""",(URL,EXCERPT))
        con.commit();con.close()

    def _db(self):
        c=sqlite3.connect(self.path)
        c.row_factory=sqlite3.Row
        return c

    def test_routed_ai_grounded_then_no_repeat_without_source_change(self):
        decision={"decision":"relevant_buyer","confidence":0.91,
                  "business_role":"masterbatch compounder sourcing materials",
                  "evidence_refs":[{"source_url":URL,
                       "excerpt":"We also source raw material additives from specialist international suppliers."}]}
        with patch.object(F.SCOPE,"active_company",return_value="LANJING"),\
             patch.object(F,"get_conn",side_effect=self._db),\
             patch.object(F,"_eligible",return_value=True),\
             patch.object(F,"_recover_official_profile",
                          return_value={"status":"cooldown","pages_saved":0}),\
             patch.object(F.AIP,"provider_status",return_value={
                 "callable":True,"mode":"codex"}),\
             patch.object(F.AIP,"classify_prospect",return_value=decision) as model:
            first=F.run_batch(limit=4)
            second=F.run_batch(limit=4)
        self.assertEqual(first["processed"],1)
        self.assertEqual(first["items"][0]["status"],"grounded")
        self.assertEqual(second["processed"],0)
        self.assertEqual(model.call_count,1)
        self.assertEqual(model.call_args.args[0]["customer_id"],"CUS-9900")
        self.assertEqual(model.call_args.args[0]["official_evidence"][0]["source_url"],URL)
        with self._db() as c:
            self.assertTrue(F.positive_review(c,"CUS-9900"))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            # Self-rated confidence is advisory; the positive model decision
            # must still have independent first-party source references.
            c.execute("UPDATE lanjing_retained_ai_fit_audit "
                      "SET model_confidence=0.55 WHERE customer_id='CUS-9900'")
            self.assertTrue(F.positive_review(c,"CUS-9900"))
            c.execute("UPDATE lanjing_retained_product_evidence SET excerpt=? "
                      "WHERE evidence_id='EV-TEST'",
                      ("Changed website description with no evidence of raw material purchasing.",))
            self.assertFalse(F.positive_review(c,"CUS-9900"))

    def test_ai_claim_without_matching_quote_cannot_qualify(self):
        decision={"decision":"relevant_buyer","confidence":0.96,
                  "business_role":"alleged buyer",
                  "evidence_refs":[{"source_url":URL,
                                    "excerpt":"We import huge volumes of AO-168 every month."}]}
        with patch.object(F.SCOPE,"active_company",return_value="LANJING"),\
             patch.object(F,"get_conn",side_effect=self._db),\
             patch.object(F,"_eligible",return_value=True),\
             patch.object(F,"_recover_official_profile",
                          return_value={"status":"cooldown","pages_saved":0}),\
             patch.object(F.AIP,"provider_status",return_value={
                 "callable":True,"mode":"codex"}),\
             patch.object(F.AIP,"classify_prospect",return_value=decision):
            output=F.run_batch(limit=2)
        self.assertEqual(output["items"][0]["status"],"ungrounded")
        with self._db() as c:
            self.assertFalse(F.positive_review(c,"CUS-9900"))

    def test_verified_real_reply_source_is_accepted_only_if_domain_matches(self):
        contact={"source":"LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:INB-EXAMPLE",
                 "email":"purchase@synthetic-masterbatch.test",
                 "verify_result":"通过","email_mx":1,"verified_at":"2026-10-27",
                 "is_do_not_send":0}
        self.assertTrue(O._source_valid(
            contact,{"domain":"https://synthetic-masterbatch.test"}))
        self.assertFalse(O._source_valid(
            {**contact,"email":"purchase@unrelated.test"},
            {"domain":"https://synthetic-masterbatch.test"}))

    def test_auto_official_profile_fetch_is_first_party_and_cooldown(self):
        """CRM, not the assistant, can fill missing official business evidence."""
        with self._db() as c:
            c.execute("DELETE FROM lanjing_retained_product_evidence")
            c.commit()
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id='CUS-9900'").fetchone())
            seen=[]
            def fetch(domain,products,max_pages):
                seen.append((domain,max_pages))
                return {"pages":[
                    {"url":URL,"page_type":"products",
                     "text":EXCERPT+" This production site has many applications in industrial polymers."},
                    {"url":"https://unrelated-vendor.test/products",
                     "page_type":"products",
                     "text":"A fabricated buyer description that should never be recorded."*5},
                    {"url":"https://synthetic-masterbatch.test/cookie",
                     "page_type":"homepage","text":"Cookies"}]}
            result=F._recover_official_profile(c,customer,researcher=fetch)
            self.assertEqual(result["pages_saved"],1)
            pages=F._official_pages(c,customer)
            self.assertEqual(len(pages),1)
            self.assertEqual(pages[0]["source_url"],URL)
            self.assertEqual(pages[0]["evidence_type"],"official_company_profile")
            repeat=F._recover_official_profile(c,customer,researcher=fetch)
            self.assertEqual(repeat["status"],"cooldown")
            self.assertEqual(len(seen),1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)


    def test_product_page_same_url_does_not_hide_company_context(self):
        with self._db() as c:
            c.execute("""CREATE TABLE lanjing_retained_company_page_evidence(
                customer_id TEXT,source_url TEXT,excerpt TEXT,page_type TEXT,
                observed_at TEXT,PRIMARY KEY(customer_id,source_url))""")
            company=("We compound plastic masterbatch for industrial buyers "
                     "and import manufacturing additives from overseas "
                     "suppliers for our own production facility."*2)
            c.execute("INSERT INTO lanjing_retained_company_page_evidence "
                      "VALUES('CUS-9900',?,?,'about','2026-10-27 12:00:00')",
                      (URL,company))
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id='CUS-9900'").fetchone())
            pages=F._official_pages(c,customer)
            self.assertEqual(len(pages),2)
            self.assertEqual({x["evidence_type"] for x in pages},
                             {"official_product","official_company_profile"})

    def test_retry_unanchored_provider_after_cooldown_not_every_cycle(self):
        a={"evidence_hash":"same","provider_status":"ungrounded",
           "analyzed_at":"2026-10-27 10:00:00"}
        self.assertFalse(F._review_due(a,"same","2026-10-27 10:01:00"))
        # A merely elapsed timer is not new proof: ungrounded AI guesses
        # must NOT be purchased repeatedly on identical input.
        self.assertFalse(F._review_due(a,"same","2026-10-27 22:00:00"))
        self.assertTrue(F._review_due(a,"different","2026-10-27 10:01:00"))
        a["provider_status"]="failed"
        self.assertFalse(F._review_due(a,"same","2026-10-27 11:00:00"))
        self.assertTrue(F._review_due(a,"same","2026-10-27 16:00:00"))
        a["provider_status"]="grounded"
        self.assertFalse(F._review_due(a,"same","2026-11-01 10:00:00"))

    def test_unchanged_grounded_nonbuyer_skips_new_source_fetch_and_ai(self):
        with self._db() as c:
            company=dict(c.execute(
                "SELECT * FROM customers WHERE id='CUS-9900'").fetchone())
            pages=F._official_pages(c,company)
            c.execute(F.TABLE)
            c.execute("""INSERT INTO lanjing_retained_ai_fit_audit
                 (customer_id,evidence_hash,decision,model_confidence,
                  business_role,evidence_refs_json,provider_status,
                  analyzed_at,version)
                 VALUES('CUS-9900',?,'nonbuyer',0.9,'seller','[]',
                        'grounded','2026-10-27',?)""",
                 (F._evidence_hash(company,pages),F.VERSION))
            c.commit()
        with patch.object(F.SCOPE,"active_company",return_value="LANJING"), \
             patch.object(F,"get_conn",side_effect=self._db), \
             patch.object(F,"_eligible",return_value=True), \
             patch.object(F,"_recover_official_profile") as fetch, \
             patch.object(F.AIP,"classify_prospect") as provider:
            result=F.run_batch(limit=4)
        self.assertEqual(result["provider_calls"],0)
        self.assertEqual(result["work_attempts"],0)
        self.assertGreaterEqual(
            result["no_progress_reasons"].get(
                "unchanged_grounded_nonbuyer_or_uncertain",0),1)
        fetch.assert_not_called()
        provider.assert_not_called()

if __name__=="__main__":
    unittest.main()
