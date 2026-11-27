import os,sqlite3,tempfile,unittest
os.environ["CRM_TEST_MODE"]="1"
import db
import customer_followup_policy_v2_migration_audit as AUDIT
from customer_followup_policy_v2_migration_audit import audit_all,audit_customer
class MigrationAuditTest(unittest.TestCase):
    def test_quote_negation_does_not_create_quote_intent(self):
        hit = AUDIT._match("本次仅提供TDS/MSDS，不报价。")
        self.assertTrue(hit is None or hit[0] != "quote_requested")
        hit = AUDIT._match("Please send TDS. We do not need a quotation at this stage.")
        self.assertTrue(hit is None or hit[0] != "quote_requested")

    def test_positive_quote_intent_still_matches(self):
        self.assertEqual(AUDIT._match("Please send us a quotation for a 20-foot container")[0], "quote_requested")
        self.assertEqual(AUDIT._match("请报价 HALS 770 CIF Busan")[0], "quote_requested")
        self.assertEqual(AUDIT._match("Please share the rates of 770 uv 40 feet container with all test reports.")[0], "quote_requested")
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.c=sqlite3.connect(os.path.join(self.tmp.name,"x.db")); self.c.row_factory=sqlite3.Row; db.init_db(self.c)
    def tearDown(self):self.c.close();self.tmp.cleanup()
    def add(self,cid,state,status="暂停"):
        self.c.execute("INSERT INTO customers(id,name,status,lifecycle_state,created_at,updated_at) VALUES(?,?,?,?,?,?)",(cid,cid,status,state,"x","x"))
    def test_pause_reason_and_reply_intent(self):
        self.add("L","paused"); self.c.execute("INSERT INTO change_log(entity,entity_id,field,reason,changed_at) VALUES('customers','L','status','客户明确本地采购','x')")
        self.add("R","replied","已回复"); self.c.execute("INSERT INTO events(id,customer_id,direction,channel,event_type,occurred_at_bj,body) VALUES('E','R','in','email','email','2026-10-01 10:00:00','Please quote AO-1010')")
        self.c.commit()
        self.assertEqual(audit_customer(self.c,"L")["suggested_disposition"],"local_source")
        self.assertEqual(audit_customer(self.c,"R")["suggested_disposition"],"quote_requested")
    def test_low_frequency_fallback_and_no_write(self):
        self.add("F","low_frequency","已发邮件"); self.c.execute("INSERT INTO tasks(id,customer_id,action,status,task_type,created_at) VALUES('T','F','review','open','low_frequency_review','x')"); self.c.commit()
        before=self.c.total_changes; out=audit_all(self.c); after=self.c.total_changes
        self.assertEqual(out["checked"],1); self.assertEqual(out["items"][0]["suggested_disposition"],"future_review"); self.assertEqual(before,after); self.assertTrue(out["read_only"])
    def test_later_emoji_does_not_erase_local_source_reply(self):
        self.add("I","replied","已回复")
        self.c.execute("INSERT INTO events(id,customer_id,direction,channel,event_type,occurred_at_bj,body) VALUES('I1','I','in','email','客户回复','2026-10-05 18:55:00','Actually we buy our needs from the local market.')")
        self.c.execute("INSERT INTO events(id,customer_id,direction,channel,event_type,occurred_at_bj,body) VALUES('I2','I','in','email','其他','2026-10-05 19:16:00','👍')")
        self.c.commit()
        x=audit_customer(self.c,"I")
        self.assertEqual(x["suggested_disposition"],"local_source")
        self.assertEqual(x["confidence"],"high")
        self.assertEqual(x["evidence_level"],"customer_inbound")
    def test_customer_barrier_beats_weaker_status_quote_text(self):
        self.add("B","paused")
        self.c.execute("INSERT INTO change_log(entity,entity_id,field,reason,changed_at) VALUES('customers','B','status','历史询价后暂停','x')")
        self.c.execute("INSERT INTO events(id,customer_id,direction,channel,event_type,occurred_at_bj,body) VALUES('B1','B','in','email','客户回复','2026-10-05 18:55:00','We cannot proceed because of anti-dumping origin restrictions.')")
        self.c.commit()
        x=audit_customer(self.c,"B")
        self.assertEqual(x["suggested_disposition"],"origin_barrier")
        self.assertEqual(x["evidence_level"],"customer_inbound")
    def test_quoted_thread_does_not_override_customer_local_source(self):
        self.add("Q","replied","已回复")
        body="Actually we buy our needs from the local market.\n------------------ Original Message ------------------\nWe can send technical TDS and COA."
        self.c.execute("INSERT INTO events(id,customer_id,direction,channel,event_type,occurred_at_bj,body) VALUES('Q1','Q','in','email','客户回复','2026-10-05 18:55:00',?)",(body,))
        self.c.commit()
        self.assertEqual(audit_customer(self.c,"Q")["suggested_disposition"],"local_source")
    def test_catalog_and_confirmed_sourcing_are_business_dispositions(self):
        self.add("C","replied","已回复")
        self.c.execute("INSERT INTO events(id,customer_id,direction,channel,event_type,occurred_at_bj,body) VALUES('C1','C','in','email','客户回复','2026-10-05 10:00:00','Could you please share a catalogue?')")
        self.add("S","replied","已回复")
        self.c.execute("INSERT INTO events(id,customer_id,direction,channel,event_type,occurred_at_bj,body) VALUES('S1','S','in','whatsapp','客户回复','2026-10-05 11:00:00','We currently purchase AO-1010, AO-168 and HALS-770.')")
        self.c.commit()
        self.assertEqual(audit_customer(self.c,"C")["suggested_disposition"],"catalog_requested")
        self.assertEqual(audit_customer(self.c,"S")["suggested_disposition"],"sourcing_confirmed")
if __name__=="__main__":unittest.main()
