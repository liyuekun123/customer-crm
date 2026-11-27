"""Synthetic full retained-customer funnel: source identity, prior contact,
owner-release, company fit, and no unauthorized outbound."""
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
import db
import lanjing_verified_research_outreach_service as M

class AllRetainedFirstTouch(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c=db.get_conn(str(Path(tmp.name)/"crm.db"))
        self.addCleanup(self.c.close)
        db.init_db(self.c)
        self.c.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links (
            lanjing_customer_id TEXT PRIMARY KEY, legacy_customer_id TEXT NOT NULL)""")
        self.c.execute("""INSERT INTO customers (
          id,name,domain,country,status,customer_type,excluded,
          created_at,updated_at)
          VALUES('CUS-SYN','Polymer Masterbatch Works','example.test',
          'Germany','待开发','masterbatch',0,'now','now')""")
        self.c.execute("""INSERT INTO lanjing_history_links VALUES('CUS-SYN','HIST-SYN')""")
        self.c.execute("""INSERT INTO contacts (
          id,customer_id,email,source,role_class,is_do_not_send,
          verify_result,email_mx,verified_at,notes)
          VALUES('CON-SYN','CUS-SYN','buy@example.test','LUOKE_SAVED_CONTACT:CON-OLD',
          '采购',0,'通过',1,'2026-10-27 08:00:00','Old card verified independently')""")
        self.c.commit()

    def _rows(self,*,suppress=False,evidence=None,release=True):
        evidence=[] if evidence is None else evidence
        customer=dict(self.c.execute("SELECT * FROM customers WHERE id='CUS-SYN'").fetchone())
        checks=[]
        def errors(cust,history,address):
            checks.append(cust.get("owner_country_release_approved"))
            return ([] if cust.get("owner_country_release_approved") else
                    ['generic migration review hold'])
        enriched={**customer,'owner_country_release_approved':release}
        with patch.object(M.POOL,"_historical_research_allowed",return_value=not suppress),\
             patch("lanjing_retained_ai_fit_service.positive_review",return_value=True),\
             patch.object(M.FIRST,"_facts",return_value=(enriched,{"evidence":evidence})),\
             patch.object(M.FIRST,"_restriction_errors",side_effect=errors),\
             patch.object(M.POOL,"_historical_priority",return_value={
                 'buyer_request_evidence_count':0}):
            rows=M._rows(self.c,unverified=False,limit=8)
        return rows,checks

    def test_verified_legacy_company_email_can_enter_approval_funnel(self):
        rows,checks=self._rows()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][0]['id'],'CON-SYN')
        self.assertIn(True,checks)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_generic_migration_hold_release_is_not_permission_to_skip_hard_blocks(self):
        self.assertEqual(len(self._rows(release=False)[0]),0)
        self.assertEqual(len(self._rows(suppress=True)[0]),0)

    def test_unverified_and_opting_out_contacts_cannot_enter(self):
        self.c.execute("UPDATE contacts SET verify_result='待核验',"
                       "is_do_not_send=1 WHERE id='CON-SYN'")
        self.c.commit()
        self.assertEqual(self._rows()[0],[])
        self.c.execute("UPDATE contacts SET verify_result='通过',"
                       "is_do_not_send=0,notes='do not contact' WHERE id='CON-SYN'")
        self.c.commit()
        self.assertEqual(self._rows()[0],[])

    def test_suspicious_cross_domain_and_unknown_source_cannot_enter(self):
        self.c.execute("UPDATE contacts SET email='buy@example-other.test' "
                       "WHERE id='CON-SYN'")
        self.c.commit()
        self.assertEqual(self._rows()[0],[])
        self.c.execute("UPDATE contacts SET email='buy@example.test',"
                       "source='Unverified 3rd party' WHERE id='CON-SYN'")
        self.c.commit()
        self.assertEqual(self._rows()[0],[])

    def test_historic_quotation_stays_in_warm_approval_lane(self):
        evidence=[{"evidence_kind":"customer_reply","direction":"in",
                   "summary":"Please quote AO-168 for us"}]
        self.assertEqual(self._rows(evidence=evidence)[0],[])

    def test_benign_historic_reply_does_not_strand_client(self):
        evidence=[{"evidence_kind":"customer_reply","direction":"in",
                   "summary":"Noted thanks"}]
        self.assertEqual(len(self._rows(evidence=evidence)[0]),1)

    def test_already_scheduled_or_sent_must_not_receive_first_touch(self):
        self.c.execute("""INSERT INTO email_outbox (
           id,customer_id,status,approval_status,subject,to_addr,created_at,updated_at)
           VALUES('EML-SYN','CUS-SYN','sent','approved','Example','buy@example.test','now','now')""")
        self.c.commit()
        self.assertEqual(self._rows()[0],[])

    def test_excluded_merged_or_identity_research_blocks_approval(self):
        self.c.execute("UPDATE customers SET excluded=1 WHERE id='CUS-SYN'")
        self.c.commit()
        self.assertEqual(self._rows()[0],[])
        self.c.execute("UPDATE customers SET excluded=0 WHERE id='CUS-SYN'")
        self.c.execute("""INSERT INTO tasks (
          id,customer_id,task_type,status,action,due_date,created_at,updated_at)
          VALUES('TSK-SYN','CUS-SYN','lanjing_existing_entity_check','open',
          'Verify identity','now','now','now')""")
        self.c.commit()
        self.assertEqual(self._rows()[0],[])

    def test_one_proposed_email_per_customer_prefers_procurement(self):
        self.c.execute("""INSERT INTO contacts (
          id,customer_id,email,source,role_class,is_do_not_send,
          verify_result,email_mx,verified_at)
          VALUES('CON-EARLY','CUS-SYN','info@example.test','LUOKE_SAVED_CONTACT:CON-SECOND',
          '其他',0,'通过',1,'2026-10-27 08:00:00')""")
        self.c.commit()
        rows,_=self._rows()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][0]['id'],'CON-SYN')

    def test_technically_plausible_adjacent_sector_still_needs_ai_verdict(self):
        self.c.execute("""UPDATE customers SET name='Synthetic Tape Co',
            customer_type='胶粘带生产商' WHERE id='CUS-SYN'""")
        self.c.commit()
        self.assertEqual(len(self._rows()[0]),1)
        self.c.execute("""UPDATE contacts SET role_class='其他' WHERE id='CON-SYN'""")
        self.c.commit()
        # A generic verified mailbox is a gateway, not proof of procurement;
        # Provider personalization must state that uncertainty.
        self.assertEqual(len(self._rows()[0]),1)

    def test_no_ai_fit_verdict_blocks_even_familiar_sector(self):
        with patch("lanjing_retained_ai_fit_service.positive_review",return_value=False):
            # _rows mocks the positive verdict for its other independent gates;
            # exercise the outer fit predicate directly.
            cust=dict(self.c.execute("SELECT * FROM customers WHERE id='CUS-SYN'").fetchone())
            self.assertFalse(M._fit_for_first_touch(cust,conn=self.c))

if __name__=="__main__":
    unittest.main()
