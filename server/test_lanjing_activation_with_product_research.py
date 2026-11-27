"""Pure synthetic approval-funnel admission tests.

Internal product research cannot block a qualified, independently verified
historical buyer. Identity, country and prohibition gates still block it.
"""
import tempfile
import unittest
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import patch
import db
import lanjing_development_activation_service as ACT

class ProductResearchDoesNotBlockQualifiedBuyer(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.conn=db.get_conn(str(Path(self.temp.name)/"crm.sqlite"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute(
          """INSERT INTO customers(id,name,country,status,source_primary,excluded,created_at,updated_at)
             VALUES('CUS-EXAMPLE','Example Composites','Germany','待开发',
               'shared_knowledge_luoke',0,'now','now')""")
        self.conn.execute("CREATE TABLE lanjing_history_links("
                          "lanjing_customer_id TEXT PRIMARY KEY,"
                          "legacy_customer_id TEXT NOT NULL)")
        self.conn.execute(
          """INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id)
             VALUES('CUS-EXAMPLE','CUS-LEGACY')""")
        self.conn.execute(
          """INSERT INTO tasks(id,customer_id,task_type,action,status,
             processing_state,kind,priority,due_date,created_at,updated_at)
             VALUES('TSK-RESEARCH','CUS-EXAMPLE',
             'lanjing_existing_product_application_research',
             'Evidence research','open','research_due','action','B',
             '2026-10-27 09:00:00','now','now')""")
        self.conn.commit()

    def _admissions(self,allowed=True,restrictions=None):
        with ExitStack() as stack:
            stack.enter_context(patch.object(ACT.FIRST,"_scope"))
            stack.enter_context(patch.object(ACT.FIRST,"_has_touch",return_value=False))
            stack.enter_context(patch.object(ACT.FIRST,"_has_customer_inbound",return_value=False))
            stack.enter_context(patch.object(ACT.FIRST,"_active_draft",return_value=None))
            stack.enter_context(patch.object(ACT.FIRST,"_pending_whatsapp",return_value=False))
            stack.enter_context(patch.object(ACT.FIRST,"_facts",return_value=(
                {"id":"CUS-EXAMPLE"},{"evidence":[
                    {"evidence_kind":"customer_reply","direction":"in","summary":"Need sample"}
                ]})))
            stack.enter_context(patch.object(ACT.FIRST,"_restriction_errors",return_value=restrictions or []))
            stack.enter_context(patch.object(ACT.FIRST,"_products",return_value=([],[{"code":"AO-168"}])))
            stack.enter_context(patch.object(ACT,"contact_choice",return_value=(
                90,None,"buyer@example.test",True,"CON-EXAMPLE")))
            stack.enter_context(patch.object(ACT.POOL,"_historical_research_allowed",
                                             return_value=allowed))
            stack.enter_context(patch.object(ACT.POOL,"_historical_priority",return_value={
                "buyer_request_evidence_count":1,"signals":[],"evidence_refs":[],"score":20}))
            return ACT.candidates(self.conn)

    def test_product_study_no_longer_blocks_evidence_based_approval(self):
        self.assertEqual(len(self._admissions()),1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_country_identity_remains_a_strict_blocker(self):
        self.conn.execute(
            "UPDATE tasks SET task_type='lanjing_existing_country_research' "
            "WHERE id='TSK-RESEARCH'")
        self.conn.commit()
        self.assertEqual(self._admissions(),[])

    def test_historical_block_still_stops_activation(self):
        self.assertEqual(self._admissions(allowed=False),[])
        self.assertEqual(self._admissions(restrictions=["hard_dnc"]),[])

if __name__=="__main__":
    unittest.main()
