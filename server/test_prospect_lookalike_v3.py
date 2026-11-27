"""Synthetic fixtures only; no live provider, DB or outbound."""
import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch
import db
import prospect_lookalike_v3 as L
import prospect_growth_readiness as G
import prospect_discovery_run_service as RUN
import prospect_discovery_settings as SETTINGS
import prospect_inventory_v3 as INV
import prospect_promotion_service as PROM
import prospect_source_roi as ROI

class LookalikeTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:");self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn);SETTINGS.seed_defaults(self.conn);self.conn.commit()
        self.addCleanup(self.conn.close)
        self.now=db.now_str()
    def seed(self,n,*,trade=False,reply=False,duplicate=False,body=None):
        cid=f"PRO-SYN-{n}";domain="s0.example" if duplicate else f"s{n}.example"
        name="Synthetic Polymer 0" if duplicate else f"Synthetic Polymer {n}"
        self.conn.execute("""INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,country_validation_status,website,domain,company_type,buyer_fit,discovery_status,created_at,updated_at)
        VALUES(?,?,?,'Vietnam','Vietnam','confirmed',?,?,'masterbatch','target_buyer','qualified',?,?)""",(cid,name,name.lower(),"https://"+domain,domain,self.now,self.now))
        self.conn.execute("INSERT INTO prospect_quality_scores(candidate_id,score_version,total_score,grade,calculated_at) VALUES(?,'v3',82,'B',?)",(cid,self.now))
        self.conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,created_at)
        VALUES(?,?,'website_page',?,?,.9,?)""",(f"PEV-SYN-{n}",cid,"https://"+domain+"/products",body or "We manufacture masterbatch. We employ 80 employees.",self.now))
        if trade:
            meta={"access_basis":"public_original","access_authorized":True,"record_ref":f"SYN-{n}","buyer_name":name,"buyer_domain":domain,
                "relation":"importer","direction":"import","product_description":"AO-1010 antioxidant","shipment_date":self.now[:10],"loading_port":"Qingdao"}
            self.conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,metadata_json,created_at)
            VALUES(?,?,'manual_trade_public',?,?,?,?)""",(f"PEV-TRADE-{n}",cid,f"https://trade.example/row/{n}",name+" imports AO-1010 antioxidant",json.dumps(meta),self.now))
        if reply:
            cust=f"CUS-SYN-{n}";eid=f"EVT-SYN-{n}"
            self.conn.execute("INSERT INTO customers(id,name,domain,country,source_primary,source_ref,created_at,updated_at) VALUES(?,?,?,'Vietnam','Prospect Discovery',?,?,?)",(cust,name,domain,cid,self.now,self.now))
            self.conn.execute("UPDATE prospect_candidates SET crm_customer_id=?,discovery_status='promoted_to_crm' WHERE id=?",(cust,cid))
            self.conn.execute("INSERT INTO change_log(entity,entity_id,field,new_value,actor,changed_at) VALUES('prospect_candidates',?,'crm_customer_id',?,'web',?)",(cid,cust,self.now))
            self.conn.execute("INSERT INTO events(id,customer_id,channel,direction,event_type,intent,occurred_at_bj) VALUES(?,?,'email','in','询价','询价',?)",(eid,cust,self.now))
            self.conn.execute("""INSERT INTO email_inbound(id,imap_folder,imap_uidvalidity,imap_uid,kind,match_status,customer_id,event_id,received_at_bj,created_at,updated_at)
                VALUES(?,'INBOX','1',?,'reply','applied',?,?,?,?,?)""",(f"IN-SYN-{n}",str(n),cust,eid,self.now,self.now,self.now))
        return cid
    def mature(self):
        for n in range(10):self.seed(n,trade=n<3,reply=3<=n<6)
        self.conn.commit()
        r=L.build(self.conn)
        self.assertTrue(r["ready"],r)
        return r["profiles"][0]
    def start(self,profile):
        self.conn.execute("BEGIN IMMEDIATE")
        return RUN.create_run(self.conn,product_codes=[],country="Vietnam",created_by=L.ORIGIN,
            strategy_context={"lookalike_profile_id":profile["profile_id"],"manual_confirmed":True})
    def test_immature_no_seed_bonus(self):
        self.seed(0)
        r=G.calculate(self.conn)["lookalike"]
        self.assertFalse(r["ready"]);self.assertEqual(r["seed_count"],0);self.assertEqual(r["score_bonus"],0)
    def test_verified_seed_grouping_and_anonymous_query(self):
        p=self.mature()
        self.assertEqual(p["seed_count"],6)
        self.assertEqual(p["size"],"medium")
        self.seed(99,trade=True,duplicate=True);self.conn.commit()
        r=L.build(self.conn)
        self.assertEqual(r["threshold"]["strong_purchase"]["actual"],3)
        self.assertEqual(r["seed_count"],6)
        plan=L.plan(self.conn,p["profile_id"],"Thailand")
        self.assertTrue(plan["eligible"],plan)
        query=json.dumps(plan["queries"],ensure_ascii=False)
        for bad in ("Synthetic Polymer","s0.example","AO-1010 antioxidant","PEV-TRADE","80 employees"):
            self.assertNotIn(bad,query)
        self.assertEqual(plan["score_bonus"],0)
        self.assertFalse(L.plan(self.conn,p["profile_id"],"India")["eligible"])
    def test_no_auto_reply_or_unverified_trade_seed(self):
        self.seed(0,trade=True,reply=True)
        self.conn.execute("UPDATE events SET intent='自动回复'")
        self.conn.execute("UPDATE prospect_evidence SET raw_text='Unrelated shipment' WHERE evidence_type='manual_trade_public'")
        self.conn.commit();r=L.build(self.conn)
        self.assertEqual(r["seed_count"],0)
        self.assertEqual(r["threshold"]["strong_purchase"]["actual"],0)
        self.assertEqual(r["threshold"]["real_replies"]["actual"],0)
    def test_manual_pilot_limits_and_retry_reservation(self):
        p=self.mature();r=self.start(p)
        self.assertLessEqual(len(r["queries"]),2)
        self.assertEqual(r["candidate_limit"],5)
        self.assertFalse(L.budget(self.conn)["available"])
        self.conn.execute("BEGIN IMMEDIATE")
        with self.assertRaises(ValueError):RUN.create_run(self.conn,product_codes=[],country="Vietnam",created_by=L.ORIGIN,strategy_context={"lookalike_profile_id":p["profile_id"],"manual_confirmed":True})
        self.conn.rollback()
        calls=[]
        out=RUN.execute_run_batch(self.conn,r["id"],searcher=lambda q,**kw:calls.append(q) or [],researcher=lambda *_:self.fail("empty results"),max_queries=1)
        self.assertEqual(len(calls),1)
        self.assertEqual(out["progress"]["lookalike_attempted_indexes"],[0])
        if out["status"]=="running":
            progress=out["progress"];progress["lookalike_attempted_indexes"]=[0,1]
            self.conn.execute("UPDATE discovery_runs SET progress_json=? WHERE id=?",(json.dumps(progress),r["id"]));self.conn.commit()
            done=RUN.execute_run_batch(self.conn,r["id"],searcher=lambda *_a,**_kw:self.fail("reserved query replay"),researcher=lambda *_:self.fail("no research"),max_queries=1)
            self.assertEqual(done["status"],"completed")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
    def test_pilot_candidate_has_only_own_evidence_and_isolation(self):
        p=self.mature();r=self.start(p)
        calls=[]
        def searcher(query,**kwargs):
            self.assertNotIn("Synthetic Polymer",query)
            return [{"title":"Independent Plastics Co Ltd | Vietnam","url":"https://independent.example/products",
                    "description":"Masterbatch manufacturer in Vietnam","provider":"test"}]
        def research(website,products):
            calls.append(website)
            return {"pages":[{"url":"https://independent.example/products","page_type":"homepage",
                    "text":"Independent Plastics Co Ltd - We manufacture masterbatch in Vietnam.","links":[]}],
                    "errors":[],"company_type":"masterbatch","emails":["info@independent.example"],
                    "phones":[],"linkedin_url":None,"combined_text":"Independent Plastics Co Ltd - We manufacture masterbatch in Vietnam.",
                    "matches":[]}
        out=RUN.execute_run_batch(self.conn,r["id"],searcher=searcher,researcher=research,max_queries=1)
        self.assertEqual(out["new_candidates"],1,out)
        self.assertEqual(calls,["https://independent.example/"])
        candidate=self.conn.execute("SELECT * FROM prospect_candidates WHERE discovery_run_id=?",(r["id"],)).fetchone()
        self.assertTrue(candidate)
        ev=[dict(x) for x in self.conn.execute("SELECT * FROM prospect_evidence WHERE candidate_id=?",(candidate["id"],))]
        evidence=json.dumps(ev,ensure_ascii=False)
        self.assertNotIn("Synthetic Polymer",evidence)
        self.assertNotIn("PEV-TRADE",evidence)
        self.assertNotIn("s0.example",evidence)
        self.assertTrue(any(p["profile_id"] in str(x["raw_text"]) for x in ev))
        self.assertEqual(ROI.candidate_sources(self.conn,candidate["id"])["primary"]["source_key"],"lookalike_pilot")
        import aq03_conversion_funnel as F
        self.assertEqual(F._source(self.conn,candidate["id"],{"created_by":L.ORIGIN})["id"],"lookalike_pilot")
        before=self.conn.total_changes
        ledger=F.calculate(self.conn)
        self.assertEqual(self.conn.total_changes,before)
        self.assertTrue(any(x["id"]=="lookalike_pilot" and x["origin"]==L.ORIGIN for x in ledger["sources"]))

        report=INV.report(self.conn,limit=100)
        self.assertEqual(next(x for x in report["items"] if x["candidate_id"]==candidate["id"])["next_action"],"pilot_isolated")
        with self.assertRaises(PROM.PromotionError):PROM.promote_candidate(self.conn,candidate["id"],actor="agent")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
    def test_gate_revalidated_before_search(self):
        p=self.mature();r=self.start(p)
        self.conn.execute("DELETE FROM prospect_evidence WHERE evidence_type='manual_trade_public'");self.conn.commit()
        out=RUN.execute_run_batch(self.conn,r["id"],searcher=lambda *_a,**_kw:self.fail("maturity changed"),researcher=lambda *_:self.fail("no research"))
        self.assertEqual(out["status"],"failed")
    def test_unknown_size_and_no_company_evidence(self):
        self.seed(0,trade=True,body="We manufacture masterbatch.")
        r=L.build(self.conn)
        self.assertEqual(r["profiles"][0]["size"],"unknown")
        self.conn.execute("UPDATE prospect_evidence SET source_url='https://other.example/products' WHERE evidence_type='website_page'")
        self.assertEqual(L.build(self.conn)["seed_count"],0)

if __name__=="__main__":unittest.main()
