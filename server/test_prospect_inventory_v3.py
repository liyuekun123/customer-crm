"""Isolated V3-04 inventory and bounded execution regression."""
import datetime as dt
import json
import os
import tempfile
import unittest
from unittest.mock import patch
import db
import prospect_inventory_v3 as I
import agent_work_service as AWS
import daily_acquisition_service as DAS
import daily_acquisition_controller as DAC
import prospect_application_enrichment as APP
import prospect_trade_enrichment as TRADE

class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=os.path.join(self.tmp.name,"crm.db")
        self.c=db.get_conn(self.path)
        db.init_db(self.c)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.c.close)
        for module in (AWS,AWS.RD):
            patcher=patch.object(module,"get_conn",lambda:db.get_conn(self.path));patcher.start();self.addCleanup(patcher.stop)
        self.now=dt.datetime.now().replace(microsecond=0)
        self.old=(self.now-dt.timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        self.stamp=self.now.strftime("%Y-%m-%d %H:%M:%S")
    def seed(self,cid,*,domain=None,country="India",state="discovered",fit="target_buyer",priority=60,attempts=0,outcome=None,reason=None):
        domain=domain or cid.lower()+".example"
        self.c.execute("""INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
          country_validation_status,website,domain,company_type,buyer_fit,review_priority,discovery_status,
          contact_research_attempts,contact_research_outcome,hold_reason,last_contact_research_at,next_contact_review_at,created_at,updated_at)
          VALUES(?,?,?,?,?,'confirmed',?,?,'manufacturer',?,?,?,?,?,?,?,?,?,?)""",
          (cid,"Synthetic "+cid+" Polymers Ltd",cid.lower(),country,country,"https://"+domain,domain,fit,priority,state,
           attempts,outcome,reason,self.old if attempts else None,self.old if state=="on_hold" else None,self.old,self.stamp))
        self.c.commit()
    def row(self,cid):
        return dict(self.c.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone())
    def evidence(self,eid,cid,url,raw,stamp,kind="website_page"):
        self.c.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at,observed_at)
          VALUES(?,?,?,?,?,?,?)""",(eid,cid,kind,url,raw,stamp,stamp));self.c.commit()
    def test_all_rows_diagnosed_and_no_writes(self):
        self.seed("PRO-C")
        self.seed("PRO-H",state="on_hold",attempts=2)
        self.seed("PRO-R",state="rejected")
        self.seed("PRO-U",fit="unknown")
        before=self.c.total_changes
        r=I.report(self.c,limit=1000)
        self.assertEqual(r["candidate_rows"],4)
        self.assertEqual(sum(r["counts"].values()),4)
        self.assertEqual(r["counts"]["review_missing_hold_reason"],1)
        self.assertEqual(r["counts"]["contact_research"],1)
        self.assertEqual(r["counts"]["identity_country"],1)
        self.assertEqual(r["counts"]["terminal"],1)
        self.assertEqual(self.c.total_changes,before)
    def test_canonical_exact_domain_country_and_no_cross_country_merge(self):
        self.seed("PRO-A",domain="same.example",priority=10)
        self.seed("PRO-B",domain="www.same.example",priority=80)
        self.seed("PRO-C",domain="same.example",country="Vietnam")
        ids,duplicates=I.canonical(self.c)
        self.assertEqual(duplicates,{"PRO-A":"PRO-B"})
        self.assertEqual(ids,{"PRO-B","PRO-C"})
        self.assertEqual(self.c.execute("SELECT count(*) FROM prospect_candidates").fetchone()[0],3)
    def test_duplicate_page_and_new_contact_timestamp_not_material(self):
        self.seed("PRO-H",state="on_hold",attempts=2,outcome="relevant_no_verified_contact",reason="no verified contact")
        raw="Synthetic company manufactures masterbatches and polymer compounds in India. Contact the technical department."
        self.evidence("PE-1","PRO-H","https://pro-h.example/about",raw,self.old)
        first=I.material(self.c,self.row("PRO-H"))
        self.evidence("PE-2","PRO-H","https://pro-h.example/about/",raw,self.stamp)
        self.evidence("PE-3","PRO-H","https://different.example/about","Another company manufactures polymer compounds and offers buyer contacts.",self.stamp)
        second=I.material(self.c,self.row("PRO-H"))
        self.assertEqual(first["fingerprint"],second["fingerprint"])
        self.assertFalse(second["new_material"])
        self.evidence("PE-4","PRO-H","https://pro-h.example/products","Synthetic company now publishes verified official details of a new PVC pipe manufacturing operation.",self.stamp)
        third=I.material(self.c,self.row("PRO-H"))
        self.assertNotEqual(second["fingerprint"],third["fingerprint"])
        self.assertTrue(third["new_material"])
    def test_unchanged_failed_action_stops_after_bounded_attempts(self):
        self.seed("PRO-A")
        item={"source_ref":"PRO-A","state":"deep_research","inventory_fingerprint":I.material(self.c,self.row("PRO-A"))["fingerprint"]}
        for n in range(2):
            self.c.execute("""INSERT INTO agent_work_runs(id,status,requested_limit,actor,started_at,finished_at,result_json)
                 VALUES(?,'completed_with_errors',1,'daily_acquisition',?,?,?)""",
                 (f"AWR-{n}",self.stamp,self.stamp,json.dumps({"results":[{"item":item,"status":"error"}]})))
        self.c.commit()
        self.assertTrue(I.unchanged_exhausted(I.previous_attempts(self.c),item))
        self.assertFalse(I.recheck(self.c,item))
        self.evidence("PE-1","PRO-A","https://pro-a.example/about","Synthetic buyer has a new independently observed official company profile and product range.",self.stamp)
        fresh={**item,"inventory_fingerprint":I.material(self.c,self.row("PRO-A"))["fingerprint"]}
        self.assertTrue(I.recheck(self.c,fresh))
    def test_priority_and_dedup_with_quota(self):
        jobs=[{"source_ref":"T","state":"review_triage"},{"source_ref":"L","state":"deep_research","buyer_fit":"unknown"},
              {"source_ref":"B","state":"contacts","buyer_fit":"target_buyer","qg03_next_action":"find_official_contact"},
              {"source_ref":"B","state":"contacts","buyer_fit":"target_buyer"},{"source_ref":"C","state":"cached_channel_verification"}]
        out=AWS._select_research_work(jobs,limit=4,allowed=I.RESEARCH,triage_slots=0)
        self.assertEqual([x["source_ref"] for x in out],["C","B","L"])
    def test_agent_does_not_hide_301st_active_candidate(self):
        for n in range(305):
            self.seed(f"PRO-{n:04}",priority=90 if n<300 else 10)
        items=AWS._prospect_items()
        self.assertEqual(len(items),305)
        self.assertIn("PRO-0304",{p["id"] for p in items})
    def test_application_sidecar_does_not_repeat_or_touch_selected_buyer(self):
        self.seed("PRO-APP")
        self.assertEqual([r["id"] for r in APP.queue(self.c)["items"]],["PRO-APP"])
        self.assertEqual(APP.queue(self.c,exclude_candidate_ids={"PRO-APP"})["items"],[])
        # Record a prior completed weak HQ03 signal, older than the cooldown.
        stamp=(self.now-dt.timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")
        self.c.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,metadata_json,provenance,created_at,observed_at)
          VALUES('PE-W','PRO-APP','application_signal','https://pro-app.example','weak','{}','hq03:application:v1',?,?)""",(stamp,stamp))
        self.c.commit()
        self.assertEqual(APP.queue(self.c)["items"],[])
        self.evidence("PE-NEW","PRO-APP","https://pro-app.example/about","Synthetic buyer manufactures newly confirmed polymer products and supplies automotive manufacturers.",self.stamp)
        self.assertEqual([r["id"] for r in APP.queue(self.c)["items"]],["PRO-APP"])
    def test_existing_initial_task_or_outbox_blocks_duplicate_candidate(self):
        self.seed("PRO-P",state="promoted_to_crm")
        self.c.execute("INSERT INTO customers(id,name,source_primary,source_ref) VALUES('CUS-P','Synthetic Buyer','Prospect Discovery','PRO-P')")
        self.c.execute("UPDATE prospect_candidates SET crm_customer_id='CUS-P' WHERE id='PRO-P'")
        self.c.execute("""INSERT INTO tasks(id,customer_id,task_type,status,is_send,note)
              VALUES('TSK-A','CUS-P','first_touch','open',1,?)""",("agent_source=prospect:PRO-P:initial\nagent_channel=email",))
        self.c.commit()
        self.assertTrue(I.first_touch_clear(self.c,"CUS-P",task_id="TSK-A"))
        self.assertFalse(I.first_touch_clear(self.c,"CUS-P"))
        self.assertEqual(I.promoted_action(self.c,self.row("PRO-P"))[0],"first_touch_existing_task")
        self.c.execute("INSERT INTO tasks(id,customer_id,task_type,status,is_send) VALUES('TSK-B','CUS-P','first_touch','open',1)")
        self.c.commit()
        self.assertFalse(I.first_touch_clear(self.c,"CUS-P",task_id="TSK-A"))
        self.assertEqual(I.promoted_action(self.c,self.row("PRO-P"))[0],"review_duplicate_task")
        self.assertEqual(I.first_touch_candidates(self.c)["tasks"],[])
