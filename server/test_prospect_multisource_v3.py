"""Synthetic source governance and historical trade rows, no live data."""
import datetime as dt
import json
import unittest
import db
import prospect_multisource_v3 as M
import prospect_purchase_application_evidence as H
import prospect_source_roi as ROI
import prospect_source_pilot as PILOT
import prospect_source_lifecycle_v3 as LIFE
import test_prospect_source_roi as F

class MultisourceTests(unittest.TestCase):
    tearDown=F.SourceRoiTests.tearDown
    cand=F.SourceRoiTests.cand
    ev=F.SourceRoiTests.ev
    def setUp(self):
        F.SourceRoiTests.setUp(self)
        self.cand("PRO-SYN")
        self.conn.execute("UPDATE prospect_candidates SET company_name='Synthetic Polymer',domain='synthetic.example' WHERE id='PRO-SYN'")
        self.c=dict(self.conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-SYN'").fetchone())
    def record(self,**changes):
        return {"access_basis":"licensed_authorized","access_authorized":True,"record_ref":"SYN-row-1",
            "buyer_name":"Synthetic Polymer","buyer_domain":"synthetic.example","relation":"buyer_importer","direction":"import",
            "product_description":"AO-1010 antioxidant","counterparty":"Synthetic Supplier","shipment_date":"2026-01-02",
            "loading_port":"Qingdao","source_country":"Vietnam","source_url":"https://data.example/row/1",
            "raw_text":"Synthetic Polymer imported AO-1010 antioxidant from Synthetic Supplier",**changes}
    def validate(self,**changes):
        r=self.record(**changes)
        return M.validated_trade(self.conn,self.c,{"metadata":r,"source_url":r["source_url"],"raw_text":r["raw_text"]},today=dt.date(2026,11,24))
    def test_china_loading_not_source_country_or_current_purchase(self):
        v=self.validate()
        self.assertTrue(v["purchase_evidence_eligible"])
        self.assertTrue(v["china_loading"])
        self.assertFalse(v["current_purchase_proven"])
        self.assertFalse(self.validate(loading_port="Singapore",source_country="China")["china_loading"])
        self.assertFalse(self.validate(loading_country="United States")["china_loading"])
    def test_access_subject_direction_date_and_product_all_independent(self):
        for changes in ({"access_authorized":False},{"buyer_name":"Different Company"},{"buyer_domain":"other.example"},
            {"direction":"export"},{"relation":"supplier"},{"shipment_date":"2027-01-01"},{"shipment_date":"2026-01"},
            {"raw_text":"Unrelated excerpt"},{"record_ref":None},{"product_description":"3812","raw_text":"Synthetic Polymer 3812"},
            {"product_description":"PVC resin","raw_text":"Synthetic Polymer PVC resin"}):
            self.assertFalse(self.validate(**changes)["purchase_evidence_eligible"],changes)
    def test_duplicate_shipment_keeps_distinct_source_but_not_second_purchase(self):
        r=self.record();r2={**r,"source_url":"https://data2.example/syn","record_ref":"SYN-ROW-2"}
        before=self.conn.total_changes
        plan=M.plan_records(self.conn,[r,r2],today=dt.date(2026,11,24))
        self.assertEqual(plan["unique_eligible_shipments"],1)
        self.assertEqual([x["status"] for x in plan["rows"]],["eligible_historical_evidence","duplicate_shipment"])
        self.assertEqual(self.conn.total_changes,before)
        for i,item in enumerate((r,r2)):
            self.conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,metadata_json,created_at)
                VALUES(?,?,'manual_trade_public',?,?,?,?)""",(f"PEV-MS-{i}",self.c["id"],item["source_url"],item["raw_text"],json.dumps(item),self.now))
        profile=H._purchase_profile(self.conn,self.c,{},[])
        self.assertEqual(sum(x.get("purchase_score",0)>0 for x in profile["items"]),1)
        self.assertEqual(sum(bool(x.get("duplicate_shipment")) for x in profile["items"]),1)
    def test_directory_cross_source_retains_primary_and_never_purchase(self):
        self.ev("PEV-MS-PRIMARY",self.c["id"],"web_search_result",json.dumps({"provider":"web_search"}))
        for sid,typ in (("SRC-SYN-EX","exhibition"),("SRC-SYN-TRADE","trade")):
            self.conn.execute("""INSERT INTO discovery_source_registry(id,source_name,source_type,provider_type,country,entry_url,is_enabled,is_public,source_only)
                 VALUES(?,?,?,?,?,?,1,1,1)""",(sid,sid,typ,"directory","India","https://"+sid.lower()+".example/members"))
            r={"source_id":sid,"source_url":"https://"+sid.lower()+".example/members","url":"https://synthetic.example/","title":"Synthetic Polymer","source_company_name":"Synthetic Polymer"}
            gen=db.IdGen(self.conn,"prospect_evidence","PEV")
            self.assertTrue(M.preserve_touch(self.conn,r,country="India",run_id="RUN-SYN",query="synthetic",evidence_gen=gen))
            self.assertFalse(M.preserve_touch(self.conn,r,country="India",run_id="RUN-SYN",query="synthetic",evidence_gen=gen))
            self.assertFalse(M.preserve_touch(self.conn,{**r,"source_company_name":"Unrelated"},country="India",run_id="RUN-SYN",query="synthetic",evidence_gen=gen))
        sources=ROI.candidate_sources(self.conn,self.c["id"])
        self.assertEqual(sources["primary"]["source_key"],"web_search")
        self.assertEqual({x["source_key"] for x in sources["assisted"]},{"web_search","SRC-SYN-EX","SRC-SYN-TRADE"})
        self.assertEqual(H._purchase_profile(self.conn,self.c,{},[])["level"],"P0")
        self.conn.execute("UPDATE discovery_source_registry SET is_public=0 WHERE id='SRC-SYN-TRADE'")
        self.assertEqual(PILOT.enabled_registry_sources(self.conn,source_type="trade",country="India"),[])
    def test_unmatched_buyer_never_creates_customer(self):
        before=self.conn.total_changes
        r=self.record(buyer_domain="new.example")
        self.assertFalse(M.plan_records(self.conn,[r])["rows"][0]["purchase_evidence_eligible"])
        self.assertEqual(self.conn.total_changes,before)

    def test_fair_source_cap_never_expands_budget(self):
        rows=[{"source_id":"A","title":str(i)} for i in range(5)]+[{"source_id":"B","title":"B"},{"source_id":"C","title":"C"}]
        self.assertEqual([x["source_id"] for x in M.fair_source_rows(rows,3)],["A","B","C"])
        self.assertEqual(M.fair_source_rows(rows,0),[])
    def test_duplicate_row_reference_and_conflict(self):
        row=self.record();check=self.validate()
        self.conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,metadata_json,created_at)
            VALUES('PEV-REPEAT',?,'manual_trade_public',?,?,?,?)""",(self.c["id"],row["source_url"],row["raw_text"],json.dumps({**row,"v3_record":check}),self.now))
        self.assertEqual(M.duplicate_trade(self.conn,self.c["id"],check,row["source_url"],row["record_ref"]),{"id":"PEV-REPEAT","conflict":False})
        changed=self.validate(shipment_date="2026-01-03")
        self.assertTrue(M.duplicate_trade(self.conn,self.c["id"],changed,row["source_url"],row["record_ref"])["conflict"])

    def test_primary_directory_type_and_assisted_do_not_reassign(self):
        import qg04_source_yield as Q
        self.ev("PEV-SOURCE-1",self.c["id"],"trade_council_directory",json.dumps({"source_id":"TRADE-SYN"}))
        self.ev("PEV-SOURCE-2",self.c["id"],"public_directory",json.dumps({"source_id":"PUBLIC-SYN"}))
        self.conn.execute("UPDATE prospect_evidence SET created_at='2020-01-01',provenance=? WHERE id='PEV-SOURCE-2'",(M.VERSION,))
        self.assertEqual(Q._source_row(self.conn,self.c["id"]),("TRADE-SYN","registry_source"))
        self.assertEqual(ROI.candidate_sources(self.conn,self.c["id"])["primary"]["source_key"],"TRADE-SYN")
