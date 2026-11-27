import hashlib, os, sqlite3, tempfile, unittest
os.environ["CRM_TEST_MODE"]="1"
import db
from customer_followup_policy_v2_projector import project_all, project_customer

def digest(c):
    h=hashlib.sha256()
    for t in ("customers","tasks","email_outbox","whatsapp_outbox","policy_decisions"):
        for r in c.execute(f"SELECT * FROM {t} ORDER BY 1"): h.update(repr(tuple(r)).encode())
    return h.hexdigest()

class ProjectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.c=sqlite3.connect(os.path.join(self.tmp.name,"crm.db")); self.c.row_factory=sqlite3.Row
        self.c.execute("PRAGMA foreign_keys=ON"); db.init_db(self.c)
        self.c.execute("INSERT INTO customers(id,name,status,created_at,updated_at) VALUES('CUS-1','Cold','已发邮件','x','x')")
        self.c.execute("INSERT INTO tasks(id,customer_id,action,status,task_type,created_at,updated_at) VALUES('TSK-1','CUS-1','wait','open','no_reply_followup','x','x')")
        self.c.execute("INSERT INTO customers(id,name,status,created_at,updated_at) VALUES('CUS-2','Quote','已回复','x','x')")
        self.c.execute("INSERT INTO sales_opportunities(id,customer_id,title,stage,created_at,updated_at) VALUES('OPP-1','CUS-2','Quote','quote_sample','x','x')"); self.c.commit()
    def tearDown(self): self.c.close(); self.tmp.cleanup()
    def test_axes(self):
        x=project_customer(self.c,"CUS-1"); self.assertEqual((x["projected"]["relationship_state"],x["projected"]["execution_state"],x["projected"]["account_tier"]),("contacted","waiting_reply","unclassified")); self.assertIsNone(x["projected"]["disposition_code"])
        x=project_customer(self.c,"CUS-2"); self.assertEqual(x["projected"]["relationship_state"],"active_opportunity"); self.assertEqual(x["projected"]["opportunity_stage"],"quote_sample"); self.assertEqual(x["projected"]["account_tier"],"A")
    def test_deterministic_read_only(self):
        before=digest(self.c); a=project_all(self.c); mid=digest(self.c); b=project_all(self.c)
        self.assertEqual((before,mid,digest(self.c)),(before,before,before)); self.assertEqual(a,b); self.assertEqual(a["checked"],2); self.assertFalse(a["mutation_contract"]["write_back"])
if __name__=="__main__": unittest.main()
