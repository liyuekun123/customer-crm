"""No live customer research: synthetic archive outage and approval split."""
import sqlite3
import unittest
from unittest.mock import patch

import db
import lanjing_initial_outreach_service as FIRST
import customer_knowledge_service as KNOWLEDGE


class IndependentCustomerHistoryOutageTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.conn.execute("CREATE TABLE lanjing_history_links(lanjing_customer_id TEXT,legacy_customer_id TEXT)")
        self.conn.execute("INSERT INTO customers(id,name,country,status,domain,excluded,created_at,updated_at) "
                          "VALUES('CUS-GATE-NEW','Fictional Compounds','印度','待开发','fictional.example',0,'2026-11-23','2026-11-23')")
        self.conn.execute("INSERT INTO contacts(id,customer_id,email,verify_result,email_mx,verified_at,source) "
                          "VALUES('CON-GATE-NEW','CUS-GATE-NEW','buyer@fictional.example','通过',1,'2026-11-23','synthetic official contact page')")
        self.conn.commit()
        company=patch.object(FIRST.LBC,'PUBLIC_BRAND','lanjing')
        company.start()
        self.addCleanup(company.stop)
        self.row={"customer_id":"CUS-GATE-NEW","to_addr":"buyer@fictional.example",
                  "subject":"Polymer additive supply","body_text":"We can supply AO-168.",
                  "body_html":"<p>We can supply AO-168.</p>",
                  "references_json":"[]","status":"awaiting_approval"}

    def test_unlinked_new_customer_can_review_draft_but_never_send_on_history_outage(self):
        with patch.object(FIRST,'_scope'),\
             patch.object(FIRST,'has_owner_release',return_value=False),\
             patch.object(KNOWLEDGE,'search_companies',
                          side_effect=KNOWLEDGE.KnowledgeQueryError('source offline')):
            _,hist=FIRST._facts(self.conn,'CUS-GATE-NEW',require_link=False)
            self.assertTrue(hist['history_lookup_unavailable'])
            self.assertNotIn('历史禁联证据', ' '.join(FIRST.approval_errors(
                self.conn,self.row)))
            errors=FIRST.approval_errors(
                self.conn,self.row,enforce_history_available=True)
            self.assertTrue(any('历史禁联' in x for x in errors),errors)

    def test_linked_legacy_customer_archive_failure_stays_fail_closed(self):
        self.conn.execute("INSERT INTO lanjing_history_links VALUES('CUS-GATE-NEW','CUS-LEGACY')")
        with patch.object(FIRST,'_scope'),\
             patch.object(FIRST,'has_owner_release',return_value=False),\
             patch.object(KNOWLEDGE,'history',
                          side_effect=KNOWLEDGE.KnowledgeQueryError('archive offline')):
            with self.assertRaises(FIRST.WorkspaceError):
                FIRST._facts(self.conn,'CUS-GATE-NEW',require_link=False)

    def test_source_recovered_explicit_suppression_remains_hard(self):
        with patch.object(FIRST,'_scope'),\
             patch.object(FIRST,'has_owner_release',return_value=False),\
             patch.object(KNOWLEDGE,'search_companies',return_value={"matches":[]}):
            _,hist=FIRST._facts(self.conn,'CUS-GATE-NEW',require_link=False)
            self.assertNotIn('history_lookup_unavailable',hist)
            self.assertFalse(FIRST._restriction_errors(
                {"country":"印度","excluded":0,"status":"待开发"},hist))
            restricted={**hist,"restrictions":[{"severity":"hard_block",
                "channel":"email","address":"buyer@fictional.example",
                "evidence_ref":"synthetic opt-out event"}]}
            self.assertTrue(FIRST._restriction_errors(
                {"country":"印度","excluded":0,"status":"待开发"},
                restricted,'buyer@fictional.example'))

