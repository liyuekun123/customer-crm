"""S1 isolated contract, evidence source separation, read-only projection."""
import sqlite3
import unittest
import ai_commercial_contracts as C
import ai_commercial_context_service as CONTEXT

class S1Contracts(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.executescript("""
          CREATE TABLE customers(id TEXT PRIMARY KEY,name TEXT,domain TEXT,
             country TEXT,customer_type TEXT,status TEXT,owner_user_id TEXT,
             excluded INT,exclude_reason TEXT,stop_reason TEXT,
             profile_md TEXT,notes TEXT,updated_at TEXT);
          CREATE TABLE contacts(id TEXT PRIMARY KEY,customer_id TEXT,name TEXT,
             role TEXT,role_class TEXT,email TEXT,whatsapp TEXT,wechat TEXT,
             verify_result TEXT,verified_at TEXT,is_do_not_send INT);
          CREATE TABLE products(code TEXT,name TEXT,category TEXT,
             applications TEXT,aliases TEXT);
          CREATE TABLE discovery_products(product_code TEXT,is_active INT,
             application_keywords_json TEXT,buyer_type_keywords_json TEXT,
             negative_keywords_json TEXT);
          CREATE TABLE crm_customer_intake(id TEXT,customer_id TEXT,
             products_json TEXT,notes TEXT,created_at TEXT,
             name TEXT,domain TEXT,aliases TEXT,status TEXT,
             evidence_json TEXT);
          CREATE TABLE crm_card_application_evidence(id TEXT,customer_id TEXT,
             card_excerpt TEXT,separate_need TEXT,confirmed_at TEXT,
             owner_user_id TEXT,source_kind TEXT,source_status TEXT);
          CREATE TABLE email_outbox(id TEXT,customer_id TEXT,contact_id TEXT,
             to_addr TEXT,subject TEXT,body_text TEXT,sent_at TEXT,
             smtp_message_id TEXT,in_reply_to TEXT,references_json TEXT);
          CREATE TABLE email_inbound(id TEXT,customer_id TEXT,contact_id TEXT,
             from_addr TEXT,subject TEXT,body_text TEXT,received_at_bj TEXT,
             in_reply_to TEXT,match_status TEXT);
          CREATE TABLE sales_opportunities(id TEXT,customer_id TEXT,
             stage TEXT,application TEXT,product_codes_json TEXT,
             demand_summary TEXT,commercial_context TEXT,updated_at TEXT);
          CREATE TABLE quotes(id TEXT,customer_id TEXT,product_code TEXT,qty REAL,
             price REAL,currency TEXT,term TEXT,incoterm TEXT,valid_until TEXT,
             created_at TEXT);
          INSERT INTO customers VALUES
             ('CUS-X','Synthetic Compounding','synthetic.test','India',
              'Engineering plastic compounder','new','usr_alex',0,NULL,NULL,
              'Compounding PA/PBT','Interested in flame retardant additives',
              '2026-11-13');
          INSERT INTO contacts VALUES
             ('CON-X','CUS-X','Director Example','Director','sales',
              'director@synthetic.test',NULL,'director_example',NULL,NULL,0);
          INSERT INTO products VALUES
             ('MCA','MCA','阻燃剂','PA compounds',NULL),
             ('AO-168','AO-168','抗氧剂','Polymer processing',NULL);
          INSERT INTO discovery_products VALUES
             ('MCA',1,'["engineering plastics"]','["compound manufacturer"]','[]'),
             ('AO-168',1,'["polypropylene"]','["masterbatch"]','[]');
          INSERT INTO crm_customer_intake VALUES
             ('INT-X','CUS-X','["flame retardant"]','No actual procurement order',
              '2026-11-11','Synthetic Compounding','synthetic.test','',
              'research_appended','[]');
          INSERT INTO crm_card_application_evidence VALUES
             ('CARD-X','CUS-X','对 MCA 感兴趣','寻找用于 PBT 的阻燃剂',
              '2026-11-12','usr_alex',
              'owner_supplied_handwritten_business_card_v1',
              'owner_confirmed_card_notes');
        """)
    def tearDown(self):self.c.close()
    def context(self,**kw):
        return CONTEXT.build(self.c,'CUS-X',owner_user_id='usr_alex',
             contact_id='CON-X',as_of='2026-11-13T10:00:00+08:00',**kw)
    def test_stable_hash_json_roundtrip_and_reject_tampering(self):
        a=self.context();b=self.context()
        self.assertEqual(a.context_hash,b.context_hash)
        self.assertEqual(C.CommercialContextV1.from_dict(a.to_dict()).context_hash,a.context_hash)
        raw=a.to_dict();raw['company']['name']='Other Corp'
        with self.assertRaises(ValueError):C.CommercialContextV1.from_dict(raw)
    def test_seller_catalogue_is_not_a_buyer_purchase_fact(self):
        c=self.context()
        self.assertIn('MCA',[x['code'] for x in c.seller_catalogue])
        self.assertFalse(next(x for x in c.seller_catalogue if x['code']=='MCA')
                         ['buyer_current_use_confirmed'])
        self.assertTrue(any(x.statement_kind=='supplier_capability'
                    and x.claim_value=='MCA' for x in c.evidence))
        self.assertFalse(any(x.claim_key=='verified_buyer_purchase'
                    for x in c.evidence))
        self.assertTrue(any(x.statement_kind=='buyer_interest' and
                    'PBT' in x.claim_value for x in c.evidence))
    def test_external_agent_import_is_a_hypothesis_not_buyer_interest(self):
        c=self.context()
        imported=[e for e in c.evidence
                  if e.claim_key.startswith("imported_")]
        self.assertTrue(imported)
        self.assertTrue(all(e.statement_kind=="hypothesis" for e in imported))
        self.assertTrue(all(e.verification_level.startswith("external_unverified")
                            for e in imported))
        direct=[e for e in c.evidence if e.statement_kind=="buyer_interest"]
        self.assertTrue(any(e.source_type=="owner_attested_card"
                            and "对 MCA 感兴趣" in e.claim_value for e in direct))
        self.assertFalse(any(e.source_type=="external_agent" for e in direct))

    def test_official_site_broad_keyword_is_not_confirmed_grade(self):
        self.c.execute("""CREATE TABLE crm_intake_research_jobs(
            id TEXT,customer_id TEXT,status TEXT,result_json TEXT,
            updated_at TEXT)""")
        self.c.execute("""INSERT INTO crm_intake_research_jobs
            VALUES('IRJ-X','CUS-X','done',?,
                  '2026-11-13')""",(__import__("json").dumps({
            "official_findings":[{
              "site":"synthetic.test",
              "application_keywords":["plastics"],
              "product_matches":[{"product_code":"MCA","match_type":"weak"}]
            }]
            }),))
        ctx=self.context()
        hints=[e for e in ctx.evidence if e.claim_key==
               "official_research_broad_sector_terms"]
        self.assertEqual(len(hints),1)
        self.assertEqual(hints[0].statement_kind,"hypothesis")
        self.assertNotIn("MCA",hints[0].claim_value)

    def test_external_seller_grade_hint_is_not_proven_buyer_demand(self):
        c=self.context()
        low_conf=[x for x in c.seller_offer_candidates
                  if x.get("source")=="external_unverified_intake"]
        # Test fixture includes an externally suggested grade not already
        # included in the first-party category ranking.
        self.assertTrue(all(not x["buyer_purchase_confirmed"]
                            and not x["technical_fit_confirmed"]
                            for x in low_conf))
        self.assertFalse(any(e.statement_kind=="buyer_fact" and
                 "buyer_purchases" in e.claim_key for e in c.evidence))

    def test_unconfirmed_or_other_owner_card_never_becomes_buyer_interest(self):
        self.c.execute("""UPDATE crm_card_application_evidence
            SET owner_user_id='usr_iris' WHERE id='CARD-X'""")
        ctx=self.context()
        self.assertFalse(any(e.source_type=="owner_attested_card"
                             and e.statement_kind=="buyer_interest"
                             for e in ctx.evidence))
        self.assertTrue(any(e.source_type=="unverified_card" and
                            e.statement_kind=="hypothesis" for e in ctx.evidence))

    def test_unknown_sender_in_matched_inbound_is_not_buyer_fact(self):
        self.c.execute("""INSERT INTO email_inbound VALUES
            ('IN-FOREIGN','CUS-X',NULL,'other@unrelated.test',
             'Re: quote','We buy AO-168 in volume.',
             '2026-11-13','<test-id>','matched')""")
        ctx=self.context()
        matches=[e for e in ctx.evidence if e.source_ref==
                 "email_inbound:IN-FOREIGN"]
        self.assertEqual(len(matches),1)
        self.assertEqual(matches[0].statement_kind,"hypothesis")
        self.assertEqual(matches[0].verification_level,"sender_unverified")
        self.assertIsNone(matches[0].subject_entity_id)
        self.assertFalse(ctx.correspondence['has_matched_buyer_reply'])

    def test_reserved_smtp_message_id_is_not_sent_history(self):
        self.c.execute("""INSERT INTO email_outbox VALUES
          ('EML-QUEUED','CUS-X','CON-X','director@synthetic.test',
           'Queued first touch','Queued copy must not count as a sent email',
           NULL,'<reserved-before-smtp>','', '[]')""")
        ctx=self.context(stage='followup')
        self.assertFalse(ctx.correspondence['has_prior_sent_email'])
        self.assertFalse(ctx.correspondence['sent_email'])
        self.assertEqual(ctx.stage_requirements['historical_sent_count'],0)

    def test_real_sent_mail_body_preserved_for_followup_continuity(self):
        sent_body=('We previously offered AO-168 and asked for a trial. '
                   'Please refer to the attached specification. ')*35
        self.c.execute("""INSERT INTO email_outbox VALUES
          ('EML-SENT','CUS-X','CON-X','director@synthetic.test',
           'Original AO-168 offer',?,'2026-11-12 10:00:00',
           '<actual-sent-message>','', '[]')""",(sent_body,))
        ctx=self.context(stage='followup')
        self.assertTrue(ctx.correspondence['has_prior_sent_email'])
        self.assertEqual(len(ctx.correspondence['sent_email']),1)
        self.assertEqual(ctx.correspondence['sent_email'][0]['body_text'],sent_body)
        self.assertEqual(ctx.stage_requirements['historical_sent_count'],1)

    def test_internal_opportunity_is_not_claimed_as_customer_direct_interest(self):
        self.c.execute("""INSERT INTO sales_opportunities VALUES
           ('OPP-X','CUS-X','open','PBT','[]',
            'MCA purchasing idea from an outside AI','unconfirmed research','2026-11-13')""")
        ctx=self.context()
        refs=[e for e in ctx.evidence if e.source_ref=="opportunity:OPP-X"]
        self.assertEqual(len(refs),1)
        self.assertEqual(refs[0].statement_kind,"hypothesis")
        self.assertNotIn(refs[0],[
            e for e in ctx.evidence if e.statement_kind=="buyer_interest"])

    def test_official_other_company_host_cannot_supply_this_buyer_evidence(self):
        self.c.execute("""CREATE TABLE crm_intake_research_jobs(
            id TEXT,customer_id TEXT,status TEXT,result_json TEXT,
            updated_at TEXT)""")
        self.c.execute("""INSERT INTO crm_intake_research_jobs
            VALUES('IRJ-OTHER','CUS-X','done',?,
                   '2026-11-13')""",(__import__("json").dumps({
            "official_findings":[{"site":"different.example",
                "application_keywords":["plastics"]}]
            }),))
        ctx=self.context()
        self.assertFalse(any(e.claim_key==
             "official_research_broad_sector_terms" for e in ctx.evidence))

    def test_unrelated_external_entity_payload_cannot_leak_into_client_context(self):
        self.c.execute("""UPDATE crm_customer_intake
            SET name='Other Unrelated Company',domain='unrelated.test',
                products_json='["AO-168"]',
                notes='This other company definitely purchases AO-168'
            WHERE id='INT-X'""")
        ctx=self.context()
        self.assertFalse(any(e.source_type=="external_agent" or
                             e.claim_key.startswith("imported_")
                             for e in ctx.evidence))
        self.assertFalse(any(x.get("source")=="external_unverified_intake"
                             for x in ctx.seller_offer_candidates))

    def test_external_contact_only_patch_not_used_as_company_research(self):
        self.c.execute("""UPDATE crm_customer_intake
            SET status='contact_added',
                notes='Contact-only patch, not evidence of demand'
            WHERE id='INT-X'""")
        ctx=self.context()
        self.assertFalse(any(e.claim_key=="imported_company_research"
                             for e in ctx.evidence))

    def test_unavailable_official_research_is_nonblocking(self):
        a=self.context()
        self.assertTrue(a.seller_catalogue)
        self.assertTrue(a.company['name'])
    def test_applied_inbound_from_known_contact_is_used_as_direct_buyer_fact(self):
        self.c.execute("""INSERT INTO email_inbound VALUES
          ('IN-APPLIED','CUS-X','CON-X','director@synthetic.test',
           'Re: PBT grade','We need MCA for PBT compounding',
           '2026-11-13','<real-buyer>','applied')""")
        ctx=self.context(stage="reply")
        matched=[e for e in ctx.evidence if e.source_ref==
                 "email_inbound:IN-APPLIED"]
        self.assertEqual(len(matched),1)
        self.assertEqual(matched[0].statement_kind,"buyer_fact")
        self.assertEqual(matched[0].subject_entity_id,"CUS-X")
        self.assertEqual(matched[0].claim_value,"We need MCA for PBT compounding")

    def test_real_matched_reply_is_buyer_fact_unsent_draft_is_not(self):
        self.c.execute("""INSERT INTO email_inbound VALUES
            ('IN-X','CUS-X','CON-X','director@synthetic.test','RE: supply',
             'Please quote 120kg AO-168', '2026-11-13','<sent-id>','matched')""")
        self.c.execute("""INSERT INTO email_outbox VALUES
            ('EML-X','CUS-X','CON-X','director@synthetic.test',
             'Unsent draft','Hello',NULL,NULL,NULL,'[]')""")
        c=self.context(stage='reply')
        self.assertTrue(any(x.source_type=='matched_inbound_email'
                       and '120kg' in x.claim_value for x in c.evidence))
        self.assertFalse(c.correspondence['has_prior_sent_email'])
        self.assertTrue(c.correspondence['has_matched_buyer_reply'])
    def test_dnc_is_delivery_only_not_email_template(self):
        self.c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-X'")
        c=self.context()
        self.assertTrue(c.delivery_constraints['recipient_do_not_send'])
        self.assertTrue(c.delivery_constraints['approval_required'])
        self.assertFalse(c.delivery_constraints['transport_authority'])
    def test_other_owner_cannot_access_projection(self):
        with self.assertRaises(PermissionError):
            CONTEXT.build(self.c,'CUS-X',owner_user_id='usr_iris',
                          as_of='2026-11-13')
    def test_contact_must_belong_to_customer(self):
        with self.assertRaises(ValueError):
            CONTEXT.build(self.c,'CUS-X',contact_id='CON-OTHER',
                          owner_user_id='usr_alex',as_of='2026-11-13')
    def test_pure_contract_reusable_without_sqlite(self):
        old=self.context().to_dict()
        # Another authorized source adapter can roundtrip JSON; no
        # database access in the portable validation/contract layer.
        x=C.CommercialContextV1.from_dict(old)
        self.assertEqual(x.recipient['email'],'director@synthetic.test')
    def test_unsupported_stage_or_invalid_claim_kinds_rejected(self):
        with self.assertRaises(ValueError):
            C.Evidence('need','grade','made_up','url','x')
        with self.assertRaises(ValueError):self.context(stage='auto_send')
if __name__=='__main__':unittest.main()
