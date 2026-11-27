"""Isolated verification of parallel recipient selection; no external contact."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import db
import services as SV
import lanjing_parallel_named_contact_service as P

class NamedParallelTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.conn=db.get_conn(str(Path(temp.name)/"synthetic.db"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("""INSERT INTO customers
            (id,name,domain,country,status,excluded,created_at,updated_at)
            VALUES('CUS-A','Test Polymer','test-polymer.example','Germany',
            '已发邮件',0,'now','now')""")
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,name,role_class,email,is_do_not_send,
             verify_result,verify_note,source)
            VALUES('CON-P','CUS-A','Buyer Test','采购','person.buyer@test-polymer.example',
                   1,'待核验',?,'LUOKE_SAVED_CONTACT:OLD-01')""",(P.CARDS.HOLD,))
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,email,is_do_not_send,verify_result,email_mx,verified_at,source)
            VALUES('CON-I','CUS-A','info@test-polymer.example',0,'通过',1,'now',
            'Agent官网研究:https://test-polymer.example')""")
        self.conn.execute("""INSERT INTO email_outbox
            (id,customer_id,contact_id,to_addr,status,approval_status,
             smtp_message_id,sent_at,created_at,updated_at)
            VALUES('EML-I','CUS-A','CON-I','info@test-polymer.example',
            'sent','approved','<synthetic>','2026-10-20 09:00','now','now')""")
        self.conn.commit()
        for p in [
            patch.object(P.LIFE,'automatic_outreach_guard',return_value={'allowed':True}),
            patch.object(P.FIRST,'_facts',return_value=({'id':'CUS-A'},{})),
            patch.object(P.FIRST,'_restriction_errors',return_value=[]),
        ]:
            p.start();self.addCleanup(p.stop)

    def test_generic_mailboxes_never_named(self):
        for addr in ('mktg@test-polymer.example','poczta@test-polymer.example',
                     'product_request@test-polymer.example',
                     'purchase@test-polymer.example',
                     'procurement@test-polymer.example',
                     'buyer@test-polymer.example',
                     'grievancecell@test-polymer.example'):
            self.assertFalse(P._named({'email':addr,'name':'Department mailbox',
                                        'role_class':'采购'}))

    def test_saved_corporate_fallback_is_verified_after_named_contact(self):
        self.conn.execute("""INSERT INTO customers
            (id,name,domain,country,status,excluded,created_at,updated_at)
            VALUES('CUS-B','Synthetic Masterbatch','test-polymer.example',
            'Vietnam','待开发',0,'now','now')""")
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,email,source,verify_result,verify_note,is_do_not_send)
            VALUES('CON-G','CUS-B','info@test-polymer.example',
            'LUOKE_SAVED_CONTACT:OLD-G','待核验',?,0)""",(P.CARDS.HOLD,))
        self.conn.commit()
        self.assertFalse(P._named(dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-G'").fetchone())))
        verifier=lambda email,check_mx: {'result':'通过','mx_status':'ok'}
        first=P.verify_pending(self.conn,limit=1,verifier=verifier)
        self.assertEqual(first['verified'],['CON-P'])
        second=P.verify_pending(self.conn,limit=1,verifier=verifier)
        self.assertEqual(second['verified'],['CON-G'])
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-G'").fetchone())
        self.assertEqual((contact['verify_result'],contact['email_mx'],
                          contact['is_do_not_send']),('通过',1,0))
        self.assertIn('不代表现任职',contact['verify_note'])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox").fetchone()[0],1)

    def test_unrelated_historical_corporate_domain_not_accepted(self):
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,email,source,verify_result,verify_note,is_do_not_send)
            VALUES('CON-W','CUS-A','info@unrelated.example',
            'LUOKE_SAVED_CONTACT:WRONG','待核验',?,0)""",(P.CARDS.HOLD,))
        self.conn.commit()
        called=[]
        P.verify_pending(self.conn,limit=3,verifier=lambda email,check_mx:
            called.append(email) or {'result':'通过','mx_status':'ok'})
        self.assertNotIn('info@unrelated.example',called)

    def test_verified_permanent_mailbox_failure_unlocks_sequential_candidate(self):
        P.verify_pending(self.conn,limit=1,verifier=lambda email,check_mx:
            {'result':'通过','mx_status':'ok'})
        self.conn.execute("""INSERT INTO email_bounces
            (id,imap_folder,imap_uidvalidity,imap_uid,recipient,outbox_id,
             customer_id,match_status,status_code,diagnostic,created_at,updated_at)
            VALUES('BOUNCE-1','INBOX','1','1','info@test-polymer.example','EML-I',
             'CUS-A','applied','5.1.1','550 user unknown','now','now')""")
        self.conn.commit()
        self.assertEqual([c['id'] for _,c in P.candidates(self.conn)],['CON-P'])

    def test_historical_import_never_turns_pending_into_dnc(self):
        # Only genuinely blocked legacy rows are suppressed. A pending
        # saved card gets is_do_not_send=0 but is NOT send-eligible.
        import sqlite3
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
            lanjing_customer_id TEXT,legacy_customer_id TEXT)""")
        self.conn.execute("""INSERT INTO lanjing_history_links
            (lanjing_customer_id,legacy_customer_id) VALUES('CUS-A','OLD-CUS-A')""")
        k=sqlite3.connect(':memory:')
        k.row_factory=sqlite3.Row
        self.addCleanup(k.close)
        k.executescript("""CREATE TABLE customer_identity(identity_id TEXT,
            legacy_customer_id TEXT);
            CREATE TABLE contact_identity(
            legacy_contact_id TEXT,customer_identity_id TEXT,
            business_email TEXT,name TEXT,role TEXT,role_class TEXT,
            phone TEXT,whatsapp TEXT,legacy_is_do_not_send INTEGER,
            legacy_verify_result TEXT,legacy_email_status TEXT,
            source_evidence TEXT);
            CREATE TABLE contact_restrictions(
            customer_identity_id TEXT,severity TEXT,channel TEXT,address TEXT);
            INSERT INTO customer_identity VALUES('CI-A','OLD-CUS-A');
            INSERT INTO contact_identity VALUES('LC-GOOD','CI-A',
              'newperson.buyer@test-polymer.example','New Buyer','Buyer','采购',
              NULL,NULL,0,NULL,NULL,'old card');
            INSERT INTO contact_identity VALUES('LC-BLOCK','CI-A',
              'blocked@test-polymer.example','Blocked Buyer','Buyer','采购',
              NULL,NULL,1,NULL,NULL,'historical opt-out');""")
        result=P.CARDS.sync(self.conn,knowledge=k,limit=10)
        self.assertEqual(result['new'],1)
        self.assertEqual(result['suppressed'],1)
        row=dict(self.conn.execute("""SELECT * FROM contacts
            WHERE email='newperson.buyer@test-polymer.example'""").fetchone())
        self.assertEqual(row['verify_result'],'待核验')
        self.assertEqual(row['is_do_not_send'],0)
        self.assertEqual(P.FIRST._contact_errors(row),
                         ['联系人尚未完成澜晶邮箱核验'])
        self.assertFalse(self.conn.execute("""SELECT 1 FROM contacts
            WHERE email='blocked@test-polymer.example'""").fetchone())

    def test_pending_verification_is_not_automatic_do_not_contact(self):
        # New imports are review-only, but they have NOT opted out.
        self.conn.execute("UPDATE contacts SET is_do_not_send=0 WHERE id='CON-P'")
        self.conn.commit()
        self.assertEqual(P.candidates(self.conn),[])
        result=P.verify_pending(self.conn,limit=1,verifier=lambda email,check_mx:
            {'result':'通过','mx_status':'ok'})
        self.assertEqual(result['verified'],['CON-P'])
        row=self.conn.execute("""SELECT verify_result,is_do_not_send,email_mx
            FROM contacts WHERE id='CON-P'""").fetchone()
        self.assertEqual(tuple(row),('通过',0,1))
        self.assertEqual(P.candidates(self.conn),[])  # no duplicate outreach

    def test_pending_candidate_gets_hard_dnd_only_on_confirmed_invalid_email(self):
        self.conn.execute("UPDATE contacts SET is_do_not_send=0 WHERE id='CON-P'")
        self.conn.commit()
        result=P.verify_pending(self.conn,limit=1,verifier=lambda email,check_mx:
            {'result':'无MX','mx_status':'none'})
        self.assertEqual(result['failed'],['CON-P'])
        row=self.conn.execute("""SELECT verify_result,is_do_not_send,email_mx
            FROM contacts WHERE id='CON-P'""").fetchone()
        self.assertEqual(tuple(row),('无MX',1,0))
        self.assertEqual(P.candidates(self.conn),[])

    def test_new_imported_named_contact_never_requires_legacy_relationship(self):
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,source,
                verify_result,verify_note,is_do_not_send)
               VALUES('CON-EXT','CUS-A','Synthetic Name',
                'named@test-polymer.example',
                'External Agent API:third_party','待核验',
                'external_agent_unverified_needs_research',0)""")
        self.conn.commit()
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-EXT'").fetchone())
        company=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-A'").fetchone())
        with patch.object(P.FIRST,"_facts",
                          return_value=(company,{"restrictions":[]})) as fact:
            self.assertTrue(P._eligible(self.conn,company,contact,pending=True))
        self.assertEqual(fact.call_args.kwargs["require_link"],False)

    def test_named_import_with_pending_general_review_bypasses_historical_rotation(self):
        self.conn.execute(
            """INSERT INTO customers(id,name,domain,country,status,excluded,
                   created_at,updated_at)
               VALUES('CUS-B','Synthetic Polymers','test-polymer.example',
                      'Germany','待开发',0,'now','now')""")
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,source,
                   verify_result,verify_note,is_do_not_send)
               VALUES('CON-B','CUS-B','Synthetic Contact',
                      'person@test-polymer.example',
                      'External Agent API:third_party','待核验',
                      'external_agent_unverified_needs_research',0)""")
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,
                   status,approval_status,created_at,updated_at)
               VALUES('EML-B','CUS-B','info@test-polymer.example',
                      'awaiting_approval','awaiting_approval','now','now')""")
        self.conn.commit()
        seen=[]
        with patch.object(P.time,"time",return_value=12345678):
            outcome=P.verify_pending(
                self.conn,limit=1,
                verifier=lambda email,check_mx:
                    seen.append(email) or {"result":"通过","mx_status":"ok"})
        self.assertEqual(outcome["verified"],["CON-B"])
        self.assertEqual(seen,["person@test-polymer.example"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-B'"
        ).fetchone()[0],"awaiting_approval")

    def test_external_agent_named_business_contact_is_technically_verified(self):
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,source,verify_result,
                 verify_note,is_do_not_send)
               VALUES('CON-EXT','CUS-A','Synthetic Person',
                 'synthetic.person@test-polymer.example',
                 'External Agent API:third_party','待核验',
                 'external_agent_unverified_needs_research',0)""")
        self.conn.commit()
        # This is independent technical validation only. Source does not
        # silently become 'official website' or confer a procurement title.
        result=P.verify_pending(self.conn,limit=10,
            verifier=lambda email,check_mx:{"result":"通过","mx_status":"ok"})
        self.assertIn("CON-EXT",result["verified"])
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-EXT'").fetchone())
        self.assertEqual(contact["source"],"External Agent API:third_party")
        self.assertEqual(contact["verify_result"],"通过")
        self.assertEqual(contact["email_mx"],1)
        self.assertEqual(contact["is_do_not_send"],0)
        self.assertIn("现任职",contact["verify_note"])
        self.assertIsNone(contact.get("role_class"))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox WHERE status='awaiting_approval'"
        ).fetchone()[0],0)

    def test_external_named_contact_explicit_human_dnc_still_blocks_mx_release(self):
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,source,verify_result,
                 verify_note,is_do_not_send)
               VALUES('CON-EXT','CUS-A','Synthetic Person',
                 'synthetic.person@test-polymer.example',
                 'External Agent API:third_party','待核验',
                 'external_agent_unverified_needs_research',1)""")
        SV.log_change(self.conn,"contacts","CON-EXT","is_do_not_send",0,1,
                      reason="operator opt out",actor="web")
        self.conn.commit()
        called=[]
        result=P.verify_pending(self.conn,limit=10,verifier=lambda email,check_mx:
            called.append(email) or {"result":"通过","mx_status":"ok"})
        self.assertNotIn("CON-EXT",result["verified"])
        self.assertNotIn("synthetic.person@test-polymer.example",called)
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-EXT'").fetchone())
        self.assertEqual(contact["verify_result"],"待核验")
        self.assertEqual(contact["is_do_not_send"],1)

    def test_unverified_person_not_sendable(self):
        self.assertEqual(P.candidates(self.conn),[])
        self.assertTrue(P._named(dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-P'").fetchone())))

    def test_verify_person_and_keep_company_inbox(self):
        output=P.verify_pending(self.conn,limit=1,
            verifier=lambda email,check_mx:{'result':'通过','mx_status':'ok'})
        self.assertEqual(output['verified'],['CON-P'])
        self.assertEqual(P.candidates(self.conn),[])  # company already contacted
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-I'").fetchone()[0],0)

    def test_manual_suppression_cannot_be_unblocked(self):
        SV.log_change(self.conn,'contacts','CON-P','is_do_not_send',0,1,
                      reason='human hold',actor='web')
        self.conn.commit()
        self.assertEqual(P.verify_pending(self.conn,limit=1,
            verifier=lambda email,check_mx:{'result':'通过','mx_status':'ok'})['verified'],[])
        self.assertEqual(P.candidates(self.conn),[])

    def test_info_is_final_replacement_only_after_named_person_permanent_bounce(self):
        self.conn.execute(
            """INSERT INTO customers(
               id,name,domain,country,status,excluded,created_at,updated_at)
               VALUES('CUS-B','Synthetic Materials','test-polymer.example',
                      'Germany','已发邮件',0,'now','now')""")
        self.conn.execute(
            """INSERT INTO contacts(
               id,customer_id,name,role_class,email,is_do_not_send,
               verify_result,email_mx,verified_at,source)
               VALUES('CON-B-P','CUS-B','Synthetic Buyer','采购',
                      'buyer2@test-polymer.example',0,'通过',1,'now',
                      'External Agent API:third_party')""")
        self.conn.execute(
            """INSERT INTO contacts(
               id,customer_id,email,is_do_not_send,verify_result,
               email_mx,verified_at,source)
               VALUES('CON-B-I','CUS-B','info@test-polymer.example',
                      0,'通过',1,'now',
                      'Agent官网研究:https://test-polymer.example/contact/')""")
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,contact_id,to_addr,status,
               approval_status,sent_at,smtp_message_id,created_at,updated_at)
               VALUES('EML-B','CUS-B','CON-B-P','buyer2@test-polymer.example',
                      'sent','approved','2026-11-01 10:00',
                      '<synthetic-personal>','now','now')""")
        self.conn.commit()
        # One ordinary initial send without actual proof of bounce or an
        # established follow-up is insufficient to use the public mailbox.
        self.assertEqual([c["id"] for a,c in P.candidates(self.conn)
                          if a["id"]=="CUS-B"],[])
        self.conn.execute(
            """INSERT INTO email_bounces(
               id,imap_folder,imap_uidvalidity,imap_uid,recipient,
               outbox_id,customer_id,match_status,status_code,diagnostic,
               created_at,updated_at)
               VALUES('BOUNCE-B','INBOX','1','1',
                'buyer2@test-polymer.example','EML-B','CUS-B','applied',
                '5.1.1','550 user unknown','now','now')""")
        self.conn.commit()
        chosen=[c for a,c in P.candidates(self.conn) if a["id"]=="CUS-B"]
        self.assertEqual([c["id"] for c in chosen],["CON-B-I"])
        self.assertFalse(P._named(chosen[0]))
        self.assertTrue(P._eligible(self.conn,
            dict(self.conn.execute(
                "SELECT * FROM customers WHERE id='CUS-B'").fetchone()),
            chosen[0],allow_general=True))

    def test_cancelled_person_draft_is_not_regenerated(self):
        P.verify_pending(self.conn,limit=1,
            verifier=lambda email,check_mx:{'result':'通过','mx_status':'ok'})
        self.conn.execute("""INSERT INTO email_outbox
            (id,customer_id,contact_id,to_addr,status,approval_status,created_at,updated_at)
            VALUES('EML-P','CUS-A','CON-P','person.buyer@test-polymer.example',
             'cancelled','revoked','now','now')""")
        self.conn.commit()
        self.assertEqual(P.candidates(self.conn),[])

    def test_bounced_person_does_not_block_generic(self):
        P.verify_pending(self.conn,limit=1,
            verifier=lambda email,check_mx:{'result':'通过','mx_status':'ok'})
        self.conn.execute("""INSERT INTO events
            (id,customer_id,bounce_addr,event_type,direction,channel,created_at)
            VALUES('EV-B','CUS-A','person.buyer@test-polymer.example','退信','in','email','now')""")
        self.conn.commit()
        self.assertEqual(P.candidates(self.conn),[])
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-I'").fetchone()[0],0)


    def test_parallel_review_creation_is_independent_and_idempotent(self):
        self.assertEqual(P.verify_pending(self.conn,limit=1,verifier=lambda email,check_mx:
            {'result':'通过','mx_status':'ok'})['verified'],['CON-P'])
        self.conn.execute("""INSERT INTO email_outbox
            (id,customer_id,contact_id,to_addr,status,approval_status,created_at,updated_at)
            VALUES('EML-I2','CUS-A','CON-I','info@test-polymer.example',
            'awaiting_approval','awaiting_approval','now','now')""")
        self.conn.commit()
        with patch.object(P.BUDGET,'snapshot',return_value={'at_cap':{'email':False}}),\
             patch.object(P.AIP,'provider_status',return_value={
                 'mode':'codex','effective_model':'test-provider'}),\
             patch.object(P.AWS,'_safe_send_time',return_value={
                 'send_at_beijing':'2026-10-29 17:00'}),\
             patch.object(P.AWS.ABS,'check',return_value={'allowed':True}),\
             patch.object(P.AWS,'_approval_reserve_check',return_value={'allowed':True}),\
             patch.object(P.FIRST,'_scope',return_value=None),\
             patch.object(P.FIRST,'copy_errors',return_value=[]),\
             patch.object(P.FIRST,'approval_errors',return_value=[]),\
             patch.object(P.EOS,'outbound_closing_errors',return_value=[]):
            result=P.prepare_batch(conn=self.conn,limit=1,author=lambda *args:
                ('Introduction to Polymer Purchasing',
                 'Dear Buyer, independent supplier introduction. Best regards,',
                 'ai_provider'))
        self.assertEqual(result['created'],0,result)  # no parallel first touches
        rows=[dict(r) for r in self.conn.execute(
            "SELECT to_addr,status,ifnull(in_reply_to,'') ref FROM email_outbox "
            "WHERE status='awaiting_approval' ORDER BY id")]
        self.assertEqual({r['to_addr'] for r in rows},
            {'info@test-polymer.example'})
        self.assertTrue(all(not r['ref'] for r in rows))
        self.assertEqual(P.candidates(self.conn),[])

if __name__=='__main__':unittest.main()
