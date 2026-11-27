"""A new public-email inquiry is researched automatically but never impersonates
an independently verified company or creates outbound customer communications."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import inbound_buyer_background_service as B
import multi_sales_imap_integrity_m708 as IMAP_INTEGRITY
import opportunity_execution_service as OES
import opportunity_service as OPS
import opportunity_task_service as OTS


class NewInquiryBackgroundTests(unittest.TestCase):
    def setUp(self):
        company_scope=patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING"})
        company_scope.start()
        self.addCleanup(company_scope.stop)
        fd,self.path=tempfile.mkstemp(prefix="new-rfq-background-",suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.now=db.now_str()
        self.inbound_id="INB-RFQ"
        self.body=(
            'My name is Andrei, purchasing manager of LLC "Tecnoprodukt". '
            "We kindly request a quote on FOB terms. "
            "AO-B215 14000 + 14000 kg, AO-168 6000 + 6000 kg. "
            "Please send us COA. Tel +7 9273127010"
        )
        self.conn.execute(
            """INSERT INTO customers(
                id,name,status,owner_user_id,source_primary,source_ref,
                created_at,updated_at
               ) VALUES('CUS-RFQ','LLC "Tecnoprodukt"','待背调',
                        'usr_alex','Email Inquiry',?,?,?)""",
            (self.inbound_id,self.now,self.now),
        )
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,
                source,source_hash,message_id,subject,body,occurred_at_bj)
                VALUES('EVT-RFQ','CUS-RFQ','email','in','客户回复',
                'Email MCP IMAP回复同步',?,?,?, ?,?)""",
                (IMAP_INTEGRITY.source_hash(
                    'INBOX','42','9900','<synthetic-rfq@example.test>'),
                 '<synthetic-rfq@example.test>','AO-B215 / AO-168',
                 self.body,self.now))
        self.conn.execute(
            """INSERT INTO email_inbound(
               id,customer_id,from_addr,from_name,subject,body_text,
               imap_folder,imap_uidvalidity,imap_uid,message_id,to_json,
               event_id,kind,match_status,received_at_bj,created_at
               ) VALUES(?,'CUS-RFQ','skmdts@yandex.ru','Andrei',
                        'AO-B215 / AO-168',?,'INBOX','42','9900',
                        '<synthetic-rfq@example.test>',
                        '["alex@lanjingchemical.com"]','EVT-RFQ',
                        'reply','applied',?,?)""",
            (self.inbound_id,self.body,self.now,self.now),
        )
        self.conn.execute(
            """INSERT INTO email_inquiry_intake(
               inbound_id,customer_id,state,classification_json,created_at,updated_at
               ) VALUES(?,'CUS-RFQ','needs_review',?,?,?)""",
            (self.inbound_id,json.dumps({
                "decision":"inquiry","confidence":0.99,
                "company_name":'LLC "Tecnoprodukt"',
                "summary":"明确询价 AO-B215 与 AO-168，要求 FOB、COA",
                "evidence_quote":"We kindly request a quote on FOB terms.",
            }),self.now,self.now),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,to_addr,subject,status,approval_status,
               sent_at,created_at,updated_at
               ) VALUES('EML-RFQ','CUS-RFQ','skmdts@yandex.ru','Re: FOB quotation',
                       'sent','approved',?,?,?)""",
            (self.now,self.now,self.now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):os.unlink(self.path)

    def customer(self):
        return dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-RFQ'"
        ).fetchone())

    def test_no_results_still_finishes_ai_preliminary_pass_without_false_verification(self):
        seen=[]
        result=B.research(self.conn,self.customer(),searcher=lambda query,limit:
                          seen.append(query) or [])
        self.assertTrue(result["ok"])
        self.assertTrue(result["ai_classification_used"])
        self.assertFalse(result["company_identity_verified"])
        self.assertEqual(result["actual_sent_ids"],["EML-RFQ"])
        self.assertEqual(len(seen),2)
        self.assertIn('询盘证据：inbound:INB-RFQ',result["report"])
        self.assertIn('未核实',result["report"])
        self.assertIn('AO-B215',result["report"])
        self.assertIn('COA',result["report"])
        self.assertIn('本公司已发送邮件',result["report"])
        self.assertNotIn("俄罗斯注册",result["report"])
        self.assertFalse(result["external_send"])

    def test_search_clues_cannot_verify_sender_identity(self):
        result=B.research(
            self.conn,self.customer(),
            searcher=lambda query,limit:[{
                "url":"https://some-directory.example/tecnoprodukt",
                "title":"Tecnoprodukt LLC listing",
                "description":"An anonymous third-party listing with no matching contact",
            }],
        )
        self.assertEqual(len(result["search_results"]),1)
        self.assertFalse(result["company_identity_verified"])
        self.assertIn("不等于同一主体",result["report"])

    def test_generic_llc_search_results_are_excluded_from_company_report(self):
        bogus=[
            {"url":"https://www.irs.gov/businesses/small-businesses-self-employed/limited-liability-company",
             "title":"Limited Liability Company (LLC)","description":"How to start an LLC"},
            {"url":"https://opencorporates.com/companies/search",
             "title":"Search for companies","description":"Search the database"},
            {"url":"https://nbd.ltd/llc-techno",
             "title":"LLC TECHNO import data","description":"Trade database"},
        ]
        item=B.research(self.conn,self.customer(),searcher=lambda q,limit:bogus)
        self.assertEqual(item["search_results"],[])
        self.assertNotIn("irs.gov",item["report"])
        self.assertNotIn("LLC TECHNO",item["report"])
        self.assertFalse(item["company_identity_verified"])

    def test_search_outage_not_misreported_as_zero_search_results(self):
        def unavailable(*_,**__):raise ConnectionError("search temporarily offline")
        result=B.research(self.conn,self.customer(),searcher=unavailable)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["search_errors"]),2)
        self.assertIn("部分公开检索未完成",result["report"])
        self.assertFalse(result["company_identity_verified"])

    def test_new_inquiry_background_worker_runs_once_without_contacting(self):
        searches=[]
        def fake_search(query,limit):
            searches.append(query)
            return []
        first=B.sync_once(lambda:db.get_conn(self.path),limit=2,searcher=fake_search)
        self.assertEqual(first["completed"],1)
        self.assertEqual(len(searches),2)
        self.assertEqual(self.customer()["profile_md"].count(B.PROFILE_MARKER),1)
        row=self.conn.execute(
            "SELECT state,reason,research_json FROM email_inquiry_intake WHERE inbound_id=?",
            (self.inbound_id,),
        ).fetchone()
        self.assertEqual(row["state"],"needs_review")
        self.assertIn("AI初步背调完成",row["reason"])
        record=json.loads(row["research_json"])
        self.assertTrue(record["ai_classification_used"])
        self.assertFalse(record["company_identity_verified"])
        opp=OPS.create_opportunity(
            self.conn,'CUS-RFQ',title='AO-B215 / AO-168 quotation',
            stage='quote_sample',actor='test'
        )
        next_action=OPS.next_best_action(self.conn,opp["id"])
        # Real buyer replies may enter human quote preparation; legal-identity
        # review remains a risk flag, not a blanket pre-quote communication ban.
        self.assertFalse(next_action["blocked"])
        self.assertFalse(next_action["auto_execute"])
        self.assertEqual(next_action["action"],"prepare_quote_sample")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=?",(opp["id"],)
        ).fetchone()[0],0)
        again=B.sync_once(lambda:db.get_conn(self.path),searcher=fake_search)
        self.assertEqual(again["checked"],0)
        self.assertEqual(again["completed"],0)
        self.assertEqual(len(searches),2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0)

    def test_spoofed_unlinked_inbound_or_bad_ai_evidence_blocks_research(self):
        self.conn.execute(
            "UPDATE email_inbound SET customer_id=NULL WHERE id=?",(self.inbound_id,)
        )
        self.assertFalse(B.research(self.conn,self.customer(),searcher=lambda *a,**k:[])["ok"])
        self.conn.execute(
            "UPDATE email_inbound SET customer_id='CUS-RFQ' WHERE id=?",(self.inbound_id,)
        )
        self.conn.execute(
            "UPDATE email_inquiry_intake SET classification_json='{}' WHERE inbound_id=?",
            (self.inbound_id,),
        )
        self.assertFalse(B.research(self.conn,self.customer(),searcher=lambda *a,**k:[])["ok"])

    def test_foreign_mailbox_or_missing_receiving_identity_never_searched(self):
        calls=[]
        finder=lambda query,limit:calls.append(query) or []
        self.conn.execute("""UPDATE email_inbound
            SET to_json='["stranger@example.test"]'
            WHERE id=?""",(self.inbound_id,))
        result=B.research(self.conn,self.customer(),searcher=finder)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"],
                         "unverified_inbound_mailbox_or_customer_owner")
        self.conn.commit()
        result=B.sync_once(lambda:db.get_conn(self.path),searcher=finder)
        self.assertEqual(result["completed"],0)
        self.assertEqual(calls,[])
        self.assertNotIn(B.PROFILE_MARKER,self.customer()["profile_md"] or "")

    def test_owner_change_during_public_research_invalidates_report(self):
        calls=[]
        def finder(query,limit):
            calls.append(query)
            if len(calls)==1:
                self.conn.execute("""INSERT INTO crm_users(
                    id,username,display_name,role,status)
                    VALUES('usr_new_owner','newowner@example.test',
                           'New Owner','sales','active')""")
                self.conn.execute("""UPDATE customers
                    SET owner_user_id='usr_new_owner' WHERE id='CUS-RFQ'""")
                self.conn.commit()
            return []
        result=B.research(self.conn,self.customer(),searcher=finder)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"],
                         "inbound_provenance_changed_during_research")
        self.assertNotIn(B.PROFILE_MARKER,self.customer()["profile_md"] or "")

    def test_opportunity_from_real_inquiry_remains_manual_no_auto_send(self):
        opp=OPS.create_opportunity(
            self.conn,'CUS-RFQ',title='AO-B215 / AO-168 offer',
            stage='quote_sample',actor='test',
        )
        created=OTS.materialize_opportunity(self.conn,opp["id"],actor="test")
        tid=created["task_id"]
        self.assertEqual(created["task_type"],"opportunity_prepare_quote_sample")
        self.assertFalse(created["recommendation"]["auto_execute"])
        task=dict(self.conn.execute("SELECT * FROM tasks WHERE id=?",(tid,)).fetchone())
        self.assertEqual(task["status"],"open")
        self.assertIn("报价",task["action"])
        self.assertNotIn(B.PROFILE_MARKER,self.customer()["profile_md"] or "")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM tasks WHERE opportunity_id=?",(opp["id"],)).fetchone()[0],
            1,
        )
        for _ in range(5):
            existing=OTS.materialize_opportunity(self.conn,opp["id"],actor="test")
            self.assertIn(existing["status"],("existing_task","reused"))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0
        )


if __name__=="__main__":
    unittest.main()
