import datetime as dt
import sqlite3
import json
import unittest
from unittest.mock import patch
import db
import acquisition_commercial_feedback_v3 as F

class CommercialFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:");self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn);self.addCleanup(self.conn.close)
        self.now=dt.datetime(2026,11,24)
        self.i=0
    def seed(self,when,*,country="India",source="SRC-A",scene="masterbatch",origin="daily_acquisition",actor="orchestrator_background",domain=None):
        self.i+=1;i=str(self.i);p="PRO-"+i;c="CUS-"+i;r="DRN-"+i
        domain=domain or f"synth{i}.example"
        self.conn.execute("INSERT INTO discovery_runs(id,created_by,status,started_at) VALUES(?,?,'completed',?)",(r,origin,when))
        self.conn.execute("""INSERT INTO worker_orchestrator_runs(id,mode,status,requested_by,started_at,created_at,updated_at)
          VALUES(?,'execute','completed',?,?,?,?)""",("ORC-"+i,actor,when,when,when))
        self.conn.execute("""INSERT INTO worker_orchestrator_steps(id,run_id,step_index,step_name,status,result_json,created_at,updated_at)
          VALUES(?,?,1,'daily_acquisition','completed',?,?,?)""",("STEP-"+i,"ORC-"+i,json.dumps({"discovery_run_id":r}),when,when))
        self.conn.execute("INSERT INTO customers(id,name,domain,country,source_ref,source_primary,created_at) VALUES(?,?,?,?,?,'Prospect Discovery',?)",(c,c,domain,country,p,when))
        self.conn.execute("""INSERT INTO prospect_candidates(id,company_name,domain,country,country_validation_status,
         crm_customer_id,discovery_run_id,discovery_status,created_at) VALUES(?,?,?,?,'confirmed',?,?,'promoted_to_crm',?)""",(p,p,domain,country,c,r,when))
        self.conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at,provenance)
          VALUES(?,?,'association_directory','https://synthetic.example/dir',?,?,'discovery_run_initial')""",("PEV-"+i,p,json.dumps({"run_id":r,"source_id":source,"buyer_icp":scene,"intent_version":"buyer-icp-v3"}),when))
        page="We manufacture masterbatch." if scene=="masterbatch" else "We manufacture plastic pipes."
        self.conn.execute("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at) VALUES(?,?,'website_page',?,?,?)",
                          ("PAGE-"+i,p,"https://"+domain+"/products",page,when))
        return p,c
    def sent(self,c,when):
        self.conn.execute("INSERT INTO email_outbox(id,customer_id,status,sent_at) VALUES(?,?,'sent',?)",("EML-"+c,c,when))
    def reply(self,c,when,intent,*,linked=True,key="1"):
        e="EVT-"+c+key
        self.conn.execute("INSERT INTO events(id,customer_id,channel,direction,event_type,intent,occurred_at_bj) VALUES(?,?,'email','in','客户回复',?,?)",(e,c,intent,when))
        if linked:self.conn.execute("""INSERT INTO email_inbound(id,imap_folder,imap_uidvalidity,imap_uid,kind,match_status,customer_id,event_id,received_at_bj)
         VALUES(?,'INBOX','1',?,'reply','applied',?,?,?)""",("IN-"+e,e,c,e,when))
    def report(self):return F.report(self.conn,as_of=self.now)
    def test_mature_lag_exclusive_sources_and_assist(self):
        p,c=self.seed("2026-09-26 10:00:00")
        self.sent(c,"2026-09-27 10:00:00")
        self.reply(c,"2026-09-28 10:00:00","询价")
        self.reply(c,"2026-09-29 10:00:00","索样",key="2")
        self.conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at,provenance)
          VALUES('ASSIST',?,'exhibition_directory','https://other.example/dir',?,'2026-09-27 10:00:00','prospect-multisource-v3')""",(p,json.dumps({"source_id":"SRC-B"})))
        self.seed("2026-11-20 10:00:00")
        self.seed("2026-09-27 10:00:00",origin="manual_api")
        self.seed("2026-09-27 11:00:00",actor="web")
        self.seed("2026-09-29 10:00:00",domain="synth1.example")
        self.conn.commit();before=self.conn.total_changes;self.conn.execute("PRAGMA query_only=ON")
        r=self.report();w=r["windows"][0]
        self.assertEqual(w["total"]["candidates"],1)
        self.assertEqual(w["total"]["positive_reply"],1)
        self.assertEqual(w["total"]["commercial"],1)
        self.assertEqual(w["dimensions"]["source"]["SRC-A"]["candidates"],1)
        self.assertEqual(w["dimensions"]["profile"]["masterbatch"]["candidates"],1)
        self.assertEqual(w["assisted_nonadditive"]["SRC-B"]["candidates"],1)
        self.assertNotIn("SRC-B",w["dimensions"]["source"])
        self.assertEqual(r["immature_d30_candidates"],1)
        self.assertEqual(self.conn.total_changes,before)
    def test_noncommercial_reply_and_bounce(self):
        p,c=self.seed("2026-09-26 10:00:00")
        self.sent(c,"2026-09-27 10:00:00")
        self.reply(c,"2026-09-28 10:00:00","自动回复")
        self.reply(c,"2026-09-28 11:00:00","拒绝",key="2")
        self.reply(c,"2026-09-29 10:00:00","询价",linked=False,key="3")
        self.reply(c,"2026-09-29 11:00:00","",key="4")
        self.conn.execute("UPDATE email_outbox SET last_bounce_at='2026-09-30 10:00:00'")
        r=self.report();w=r["windows"][0]["total"]
        self.assertEqual((w["automatic_reply"],w["negative_reply"],w["human_reply"],w["bounce"]),(1,1,1,1))
        self.assertEqual(w["commercial"],0)
        self.assertEqual(r["data_gaps"]["email_reply_without_applied_lineage"],1)
    def test_late_business_artifacts_and_wrong_customer(self):
        p,c=self.seed("2026-08-27 10:00:00")
        self.sent(c,"2026-08-28 10:00:00")
        self.reply(c,"2026-10-05 10:00:00","询价")
        self.conn.execute("""INSERT INTO sales_opportunities(id,customer_id,source_candidate_id,title,stage,created_at,closed_at)
          VALUES('OP',?,?,'Synthetic opportunity','won','2026-09-01 10:00:00','2026-10-20 10:00:00')""",(c,p))
        self.conn.execute("INSERT INTO quotes(id,customer_id,opportunity_id,created_at) VALUES('Q',?,'OP','2026-10-01 10:00:00')",(c,))
        self.conn.execute("INSERT INTO opportunity_samples(id,customer_id,opportunity_id,status,created_at,updated_at) VALUES('S',?,'OP','awaiting_details','2026-09-10','2026-09-10')",(c,))
        self.conn.execute("INSERT INTO quotes(id,customer_id,created_at) VALUES('UNLINKED',?,'2026-09-01')",(c,))
        r=self.report()["same_cohort_d30_d60"]
        self.assertEqual(r["D30"]["commercial"],0)
        self.assertEqual(r["D60"]["commercial"],1)
        self.assertEqual((r["D60"]["quoted"],r["D60"]["won"],r["D60"]["sample_shipped"]),(1,1,0))
        self.conn.execute("UPDATE opportunity_samples SET shipped_at='2026-10-03',status='shipped'")
        self.assertEqual(self.report()["same_cohort_d30_d60"]["D60"]["sample_shipped"],1)
        self.conn.execute("UPDATE customers SET source_ref='wrong' WHERE id=?",(c,))
        self.assertEqual(self.report()["same_cohort_d30_d60"]["D60"]["commercial"],0)
    def test_stable_windows_advisory_and_switch_rollback(self):
        for day in ("2026-07-28","2026-08-27","2026-09-26"):
            for k in range(40):
                p,c=self.seed(day+" 10:00:00",country="India" if k<20 else "Vietnam",source="SRC-A" if k<20 else "SRC-B",scene="masterbatch" if k<20 else "pipe")
                self.sent(c,day+" 11:00:00")
                if k<10 or 20<=k<23:self.reply(c,day+" 12:00:00","询价")
        r=self.report()
        self.assertEqual(r["status"],"stable_advisory")
        self.assertTrue(any(x["dimension"]=="country" and x["value"]=="India" and x["direction"]=="increase" for x in r["recommendations"]))
        rows=[{"country":"Vietnam","priority":"normal"},{"country":"India","priority":"normal"},{"country":"Thailand","priority":"normal"}]
        with patch.dict("os.environ",{"CRM_V311_FEEDBACK_RUNTIME":"1","CRM_V311_FEEDBACK_ACCEPTED":"0"}):
            self.assertEqual(F.bounded_country(rows,r,priority_rank=lambda p:p),(rows,False))
        with patch.dict("os.environ",{"CRM_V311_FEEDBACK_RUNTIME":"1","CRM_V311_FEEDBACK_ACCEPTED":"1"}):
            r=self.report();out,changed=F.bounded_country(rows,r,priority_rank=lambda p:p)
            self.assertTrue(changed);self.assertEqual([x["country"] for x in out],["India","Vietnam","Thailand"])
            self.assertEqual(F.bounded_country(rows,r,priority_rank=lambda p:p,protected=True),(rows,False))
            rows[0]["priority"]="high"
            self.assertEqual(F.bounded_country(rows,r,priority_rank=lambda p:p),(rows,False))
        self.conn.execute("UPDATE events SET intent='自动回复' WHERE occurred_at_bj<'2026-08-01'")
        self.assertEqual(self.report()["recommendations"],[])
    def test_search_scene_cannot_become_buyer_profile(self):
        p,c=self.seed("2026-09-26 10:00:00")
        self.conn.execute("UPDATE prospect_evidence SET source_url='https://unrelated.example/products' WHERE evidence_type='website_page'")
        self.assertEqual(self.report()["windows"][0]["dimensions"]["profile"]["unknown"]["candidates"],1)
    def test_no_lookahead_or_duplicate_promotion_credit(self):
        p,c=self.seed("2026-09-26 10:00:00")
        self.sent(c,"2026-09-27 10:00:00")
        self.reply(c,"2026-10-30 10:00:00","询价")
        self.assertEqual(self.report()["windows"][0]["total"]["positive_reply"],0)
        self.conn.execute("UPDATE prospect_evidence SET created_at='2026-11-05' WHERE evidence_type='website_page'")
        self.assertEqual(self.report()["windows"][0]["dimensions"]["profile"]["unknown"]["candidates"],1)
    def test_empty_and_zero_denominator(self):
        r=self.report()
        self.assertEqual(r["recommendations"],[])
        self.assertIsNone(r["windows"][0]["total"]["commercial_rate"])
        self.assertIsNone(r["windows"][0]["total"]["positive_reply_per_sent"])
        with self.assertRaises(ValueError):F.report(self.conn,as_of="bad")
