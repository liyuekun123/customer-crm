import os
import tempfile
import unittest
import hashlib
import json
from unittest import mock

import db
import prospect_promotion_service as PPS
import prospect_discovery_run_service as RUN
import prospect_crm_research_backfill as BACKFILL
import prospect_crm_research_transfer as TRANSFER


class ProspectPromotionTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="prospect-promotion-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _candidate(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")

        def searcher(query, limit=6):
            return [{
                "title": "Alpha Additives Pvt Ltd",
                "url": "https://alpha-promote.example/products",
                "description": "Polymer additives distributor",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{
                    "url": "https://alpha-promote.example/products",
                    "page_type": "products",
                    "text": "Antioxidant 1010 polymer additives distributor",
                    "links": [],
                }],
                "errors": [],
                "company_type": "distributor",
                "emails": ["sales@alpha-promote.example"],
                "phones": ["+91 98765 00000"],
                "linkedin_url": None,
                "combined_text": "Antioxidant 1010 polymer additives distributor",
                "matches": [{
                    "product_code": "AO-1010", "match_type": "strong", "match_score": 40,
                    "reason": "exact AO-1010", "evidence_count": 1,
                    "evidence": [{
                        "source_url": "https://alpha-promote.example/products",
                        "page_type": "products", "match_type": "strong",
                        "reason": "exact AO-1010", "matched_terms": ["antioxidant 1010"],
                    }],
                }],
            }

        RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        return self.conn.execute("SELECT id FROM prospect_candidates").fetchone()["id"]

    def test_human_promotion_creates_customer_contact_event_task_and_is_idempotent(self):
        pid = self._candidate()
        result = PPS.promote_candidate(self.conn, pid, actor="test")
        self.conn.commit()
        self.assertTrue(result["created"])
        cid = result["customer_id"]
        customer = dict(self.conn.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone())
        self.assertEqual(customer["source_primary"], "Prospect Discovery")
        self.assertEqual(customer["source_ref"], pid)
        self.assertEqual(customer["status"], "待背调")
        self.assertEqual(customer["country"], "印度")
        # V2: only explicitly human-accepted prospect contacts cross into formal CRM.
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE customer_id=?", (cid,)
        ).fetchone()[0], 0)
        event = self.conn.execute(
            "SELECT * FROM events WHERE customer_id=? AND subject='潜客发现入库'", (cid,)
        ).fetchone()
        self.assertIsNotNone(event)
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE customer_id=? AND action LIKE '背调：%'", (cid,)
        ).fetchone()
        self.assertIsNotNone(task)
        self.assertEqual(task['id'], result['task_id'])
        self.assertEqual(task['status'], 'open')
        self.assertIsNotNone(task['due_date'])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE customer_id=?", (cid,)).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox WHERE customer_id=?", (cid,)).fetchone()[0],
            0,
        )
        second = PPS.promote_candidate(self.conn, pid, actor="test")
        self.assertFalse(second["created"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(second["customer_id"], cid)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM customers WHERE id=?", (cid,)).fetchone()[0], 1
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id=?", (cid,)).fetchone()[0], 1
        )
        self.assertTrue(result["guard"]["can_promote"])

    def test_official_downstream_category_allows_research_without_sku_or_outreach(self):
        pid = self._candidate()
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id=?", (pid,))
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='target_buyer', "
            "country_validation_status='confirmed' WHERE id=?", (pid,)
        )
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=? WHERE candidate_id=? AND evidence_type='website_page'",
            ("We manufacture plastic masterbatch compounds for industrial polymer "
             "processors. Our company manufactures specialty color masterbatches "
             "and polymer solutions for extrusion and injection molding. " * 3, pid),
        )
        with mock.patch.dict(os.environ, {'CRM_PROSPECT_CATEGORY_RESEARCH_V2': '1'}):
            guard = PPS.promotion_guard(self.conn, pid)
            self.assertTrue(guard['category_research_eligible'])
            self.assertFalse(any('SKU' in reason for reason in guard['hard_blocks']))
            result = PPS.promote_candidate(self.conn, pid, actor='test', override=True,
                                           override_reason='Verified first-party production category')
        self.assertTrue(result['created'])
        self.assertFalse(result['outbound_authorized'])
        self.assertIsNotNone(result['task_id'])
        self.assertEqual(self.conn.execute(
            'SELECT COUNT(*) FROM email_outbox WHERE customer_id=?',
            (result['customer_id'],)).fetchone()[0], 0)

    def test_category_research_admission_is_off_until_canary_enabled(self):
        pid = self._candidate()
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id=?", (pid,))
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='target_buyer', "
            "country_validation_status='confirmed' WHERE id=?", (pid,)
        )
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=? WHERE candidate_id=? AND evidence_type='website_page'",
            ('Our company manufactures polymer masterbatch compounds for processors. ' * 4, pid),
        )
        with mock.patch.dict(os.environ, {'CRM_PROSPECT_CATEGORY_RESEARCH_V2': '0'}):
            guard = PPS.promotion_guard(self.conn, pid)
        self.assertFalse(guard['category_research_eligible'])
        self.assertFalse(guard['can_promote'])

    def test_unverified_category_never_bypasses_product_match(self):
        pid = self._candidate()
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id=?", (pid,))
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='target_buyer', "
            "country_validation_status='confirmed' WHERE id=?", (pid,)
        )
        guard = PPS.promotion_guard(self.conn, pid)
        self.assertFalse(guard['category_research_eligible'])
        self.assertTrue(any('类别证据' in reason for reason in guard['hard_blocks']))

    def test_promotion_syncs_only_accepted_contacts_primary_first_and_is_idempotent(self):
        pid=self._candidate(); now=db.now_str()
        rows=[
          ('PC-A',pid,'Alice','Procurement Manager','procurement','alice@alpha-promote.example','+919111111111',1,'accepted'),
          ('PC-B',pid,'Bob','Export Sales','sales_referral','bob@alpha-promote.example','+919222222222',0,'accepted'),
          ('PC-C',pid,'Carol','R&D Manager','rd','carol@alpha-promote.example','+919333333333',0,'verified'),
        ]
        for x in rows:
            self.conn.execute("""INSERT INTO prospect_contacts(id,candidate_id,name,job_title,role_type,email,phone,is_primary,verification_status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(*x,now,now))
        r=PPS.promote_candidate(self.conn,pid,actor='test'); self.conn.commit(); cid=r['customer_id']
        contacts=[dict(x) for x in self.conn.execute("SELECT * FROM contacts WHERE customer_id=? ORDER BY is_primary DESC,id",(cid,))]
        self.assertEqual(len(contacts),2); self.assertEqual(contacts[0]['name'],'Alice'); self.assertTrue(contacts[0]['is_primary'])
        self.assertEqual({x['name'] for x in contacts},{'Alice','Bob'}); self.assertNotIn('Carol',{x['name'] for x in contacts})
        self.assertIn('Prospect Discovery',contacts[0]['source']); self.assertIn('PC-A',contacts[0]['notes'])
        second=PPS.promote_candidate(self.conn,pid,actor='test'); self.assertTrue(second['idempotent'])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM contacts WHERE customer_id=?",(cid,)).fetchone()[0],2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE customer_id=?",(cid,)).fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox WHERE customer_id=?",(cid,)).fetchone()[0],0)

    def test_promotion_preserves_full_research_and_labels_hypotheses(self):
        pid=self._candidate(); now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,
               source_title,raw_text,confidence,metadata_json,provenance,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            ("PE-APPLICATION",pid,"application_signal",
             "https://alpha-promote.example/applications","Applications",
             "Full raw page: PVC films, trial additives and UV absorbers.",
             0.74,json.dumps({"resins":["PVC"],"applications":["film"],
             "category_hypotheses":["UV Absorber"],
             "candidate_products":[{"product_code":"UV-531","reason":"film application only"}]}),
             "hq03:application:v1",now))
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,
               source_title,raw_text,confidence,metadata_json,provenance,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            ("PE-PURCHASE",pid,"purchase_signal",
             "https://alpha-promote.example/about","Purchase assessment",
             "No actual RFQ or invoice.",0.87,
             json.dumps({"level":"P1","has_confirmed_trade_buyer":False,
                         "interpretation":"Product-use signal only, not confirmed procurement."}),
             "hq03:purchase:v1",now))
        self.conn.execute(
            """INSERT INTO prospect_contacts(id,candidate_id,name,email,source_url,
               verification_status,source_text,linkedin,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            ("PC-UNVERIFIED",pid,"Unknown Person","unverified@random.example",
             "https://directory.example/contact","pending",
             "Original contact directory excerpt.","https://linkedin.example/person",now,now))
        self.conn.execute(
            """INSERT INTO prospect_timing_signals(
               id,candidate_id,signal_type,signal_date,source_url,confidence,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            ("PT-FAIR",pid,"trade_fair","2026-10-02",
             "https://alpha-promote.example/news",0.63,now))
        result=PPS.promote_candidate(self.conn,pid,actor="test")
        self.conn.commit(); cid=result["customer_id"]
        profile=self.conn.execute("SELECT profile_md FROM customers WHERE id=?",(cid,)).fetchone()[0]
        self.assertIn(pid,profile)
        self.assertIn("https://alpha-promote.example/applications",profile)
        self.assertIn("UV-531",profile)
        self.assertIn("仅适配假设",profile)
        self.assertIn("真实贸易买家证据：未证实",profile)
        self.assertIn("待核验线索（不可直接发信）",profile)
        self.assertIn("trade_fair",profile)
        self.assertNotIn("Full raw page:",profile)
        snapshot=dict(self.conn.execute(
            "SELECT * FROM crm_prospect_research_snapshots WHERE customer_id=?",(cid,)
        ).fetchone())
        self.assertEqual(snapshot["candidate_id"],pid)
        self.assertEqual(snapshot["snapshot_hash"],
                         hashlib.sha256(snapshot["snapshot_json"].encode()).hexdigest())
        original=json.loads(snapshot["snapshot_json"])
        self.assertTrue(any(e["id"]=="PE-APPLICATION" and "Full raw page:" in e["raw_text"]
                            for e in original["evidence"]))
        self.assertTrue(any(pc["id"]=="PC-UNVERIFIED" and pc["source_text"]==
                            "Original contact directory excerpt." for pc in original["contacts"]))
        self.assertEqual(original["timing_signals"][0]["id"],"PT-FAIR")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE customer_id=?",(cid,)).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE customer_id=?",(cid,)).fetchone()[0],0)
        self.assertTrue(PPS.promote_candidate(self.conn,pid,actor="test")["idempotent"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM crm_prospect_research_snapshots WHERE customer_id=?",(cid,)
        ).fetchone()[0],1)

    def test_historical_backfill_does_not_override_manual_profile_or_wrong_source(self):
        pid=self._candidate()
        result=PPS.promote_candidate(self.conn,pid,actor="test")
        cid=result["customer_id"]
        self.conn.execute("DELETE FROM crm_prospect_research_snapshots WHERE customer_id=?",(cid,))
        self.conn.execute("UPDATE customers SET profile_md=NULL WHERE id=?",(cid,))
        preview=BACKFILL.repair(self.conn,apply=False)
        self.assertEqual((preview["profiles_created"],preview["snapshots_created"]),(1,1))
        self.assertIsNone(self.conn.execute(
            "SELECT profile_md FROM customers WHERE id=?",(cid,)).fetchone()[0])
        fixed=BACKFILL.repair(self.conn,apply=True)
        self.assertEqual((fixed["profiles_created"],fixed["snapshots_created"]),(1,1))
        self.assertIn(pid,self.conn.execute(
            "SELECT profile_md FROM customers WHERE id=?",(cid,)).fetchone()[0])
        again=BACKFILL.repair(self.conn,apply=True)
        self.assertEqual((again["profiles_created"],again["snapshots_created"]),(0,0))
        self.conn.execute("UPDATE customers SET profile_md='人工维护档案' WHERE id=?",(cid,))
        BACKFILL.repair(self.conn,apply=True)
        self.assertEqual(self.conn.execute(
            "SELECT profile_md FROM customers WHERE id=?",(cid,)).fetchone()[0],"人工维护档案")
        self.conn.execute("UPDATE customers SET source_ref='PRO-MISMATCH' WHERE id=?",(cid,))
        self.assertEqual(BACKFILL.repair(self.conn,apply=False)["source_link_verified"],0)

    def test_promoted_customer_can_view_all_unsynced_research_contacts_without_send_rights(self):
        pid=self._candidate(); now=db.now_str()
        contacts=[
            ("PC-ACCEPT",pid,"ventas@alpha-promote.example",None,"accepted"),
            ("PC-HR",pid,"rrhh@alpha-promote.example",None,"discovered"),
            ("PC-WA",pid,None,"+5491139136474","discovered"),
        ]
        for rid,cid,email,phone,status in contacts:
            self.conn.execute(
                """INSERT INTO prospect_contacts(
                   id,candidate_id,email,phone,verification_status,source_url,
                   confidence,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (rid,cid,email,phone,status,"https://alpha-promote.example/",0.7,now,now))
        result=PPS.promote_candidate(self.conn,pid,actor="test")
        cid=result["customer_id"]
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE customer_id=?",(cid,)).fetchone()[0],1)
        pending=TRANSFER.customer_pending_research_contacts(self.conn,cid)
        self.assertEqual({x["id"] for x in pending},{"PC-HR","PC-WA"})
        self.assertTrue(all(x["research_only"] and not x["can_auto_send"] for x in pending))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE customer_id=?",(cid,)).fetchone()[0],0)
        # Later research status changes are visible, but still do not create
        # a formal sendable contact.
        self.conn.execute(
            "UPDATE prospect_contacts SET verification_status='accepted' WHERE id='PC-HR'")
        latest=TRANSFER.customer_pending_research_contacts(self.conn,cid)
        self.assertEqual(next(x for x in latest if x["id"]=="PC-HR")["verification_status"],"accepted")
        # Removing a discovery row must not discard the promotion-time archive.
        self.conn.execute("DELETE FROM prospect_contacts WHERE id='PC-WA'")
        retained=TRANSFER.customer_pending_research_contacts(self.conn,cid)
        self.assertEqual({x["id"] for x in retained},{"PC-HR","PC-WA"})
        # A mismatched source link must not expose a different prospect's leads.
        self.conn.execute(
            "UPDATE customers SET source_ref='PRO-UNLINKED' WHERE id=?",(cid,))
        self.assertEqual(
            TRANSFER.customer_pending_research_contacts(self.conn,cid),[])

    def test_promotion_defaults_best_accepted_contact_to_primary_when_none_selected(self):
        pid=self._candidate(); now=db.now_str()
        self.conn.execute("""INSERT INTO prospect_contacts(id,candidate_id,name,role_type,email,is_primary,verification_status,confidence,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",('PC-GENERAL',pid,None,'unknown','admin@alpha-promote.example',0,'accepted',0.7,now,now))
        r=PPS.promote_candidate(self.conn,pid,actor='test'); self.conn.commit(); cid=r['customer_id']
        contact=dict(self.conn.execute("SELECT * FROM contacts WHERE customer_id=?",(cid,)).fetchone())
        self.assertEqual(contact['email'],'admin@alpha-promote.example')
        self.assertTrue(contact['is_primary'])

    def test_existing_customer_blocks_promotion(self):
        pid = self._candidate()
        p = dict(self.conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (pid,)).fetchone())
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            ("CUS-DUP", "Duplicate", p["normalized_name"], p["domain"], now, now),
        )
        self.conn.commit()
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn, pid, actor="test")
        self.assertEqual(
            self.conn.execute("SELECT discovery_status FROM prospect_candidates WHERE id=?", (pid,)).fetchone()[0],
            "qualified",
        )

    def test_existing_customer_still_blocks_override(self):
        pid = self._candidate()
        p = dict(self.conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (pid,)).fetchone())
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            ("CUS-DUP2", "Duplicate Two", p["normalized_name"], p["domain"], now, now),
        )
        self.conn.commit()
        guard = PPS.promotion_guard(self.conn, pid)
        self.assertIn("CUS-DUP2", " ".join(guard["hard_blocks"]))
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(
                self.conn, pid, actor="test", override=True,
                override_reason="人工确认确实需要新建",
            )

    def test_seo_page_title_is_hard_blocked_from_crm_promotion(self):
        pid = self._candidate()
        self.conn.execute(
            """UPDATE prospect_candidates
               SET company_name='UV Stabilizer Masterbatches Manufacturer and Supplier',
                   normalized_name='uv stabilizer masterbatches manufacturer supplier',
                   website='https://kanplas.com/',domain='kanplas.com'
               WHERE id=?""",
            (pid,),
        )
        self.conn.commit()
        guard = PPS.promotion_guard(self.conn, pid)
        self.assertTrue(guard["company_identity_quality"]["suspicious"])
        self.assertTrue(any("SEO" in x for x in guard["hard_blocks"]))
        self.assertFalse(guard["can_promote"])
        self.assertFalse(guard["can_override"])
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(
                self.conn, pid, actor="test", override=True,
                override_reason="人工确认业务相关",
            )

    def test_country_mismatch_blocks_promotion_even_if_historical_status_confirmed(self):
        pid=self._candidate()
        self.conn.execute(
            """UPDATE prospect_candidates SET country='India',
                      target_country='Netherlands',country_validation_status='confirmed'
               WHERE id=?""",(pid,))
        self.conn.commit()
        guard=PPS.promotion_guard(self.conn,pid)
        self.assertFalse(guard["can_promote"])
        self.assertTrue(any("Netherlands" in text for text in guard["hard_blocks"]))
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn,pid,actor="test",override=True,
                                   override_reason="市场已确认")

    def test_aq02_category_fit_advisory_does_not_unlock_product_or_hold_gates(self):
        import json
        import prospect_category_fit_service as CF
        pid = self._candidate()
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id=?", (pid,))
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='on_hold' WHERE id=?", (pid,)
        )
        self.conn.execute(CF.DDL)
        self.conn.execute(
            """INSERT INTO prospect_category_fit_shadow
               (candidate_id,audit_version,verdict,identity_state,canonical_name,
                category_json,evidence_json,gaps_json,rationale,review_hash,reviewed_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (pid,CF.VERSION,"can_develop","verified_official","Alpha Additives Pvt Ltd",
             json.dumps(["Antioxidant"]),json.dumps([{"source_url":"https://alpha-promote.example/products",
             "category":"Antioxidant","purchase_proof":False,"sku_proof":False}]),
             json.dumps([]),"Official additive production supports an inquiry","AQ02TEST",db.now_str()),
        )
        guard=PPS.promotion_guard(self.conn,pid)
        self.assertEqual(guard["category_fit_shadow"]["verdict"],"can_develop")
        self.assertTrue(guard["category_fit_shadow"]["advisory_only"])
        self.assertFalse(guard["category_fit_shadow"]["purchase_proof"])
        self.assertFalse(guard["can_promote"])
        self.assertFalse(guard["can_override"])
        self.assertIn("缺少具体产品匹配或已核实的官网业务类别证据", guard["hard_blocks"])
        self.assertIn("候选处于暂缓状态，请先恢复审核状态",guard["hard_blocks"])
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn,pid,actor="daily_acquisition")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_platform_candidate_is_hard_blocked_even_with_stored_strong_match(self):
        pid = self._candidate()
        self.conn.execute(
            """UPDATE prospect_candidates
               SET company_name='Indotrading',normalized_name='indotrading',
                   website='https://indotrading.com/',domain='indotrading.com'
               WHERE id=?""",
            (pid,),
        )
        self.conn.commit()
        guard = PPS.promotion_guard(self.conn, pid)
        self.assertTrue(guard["company_identity_quality"]["platform_signal"])
        self.assertTrue(any("目录/Marketplace" in x for x in guard["hard_blocks"]))
        self.assertFalse(guard["can_promote"])

    def test_stale_app_strong_match_is_revalidated_before_promotion(self):
        pid = self._candidate()
        now = db.now_str()
        self.conn.execute(
            """INSERT OR REPLACE INTO discovery_products(
                 product_code,category,exact_keywords_json,generic_keywords_json,
                 application_keywords_json,buyer_type_keywords_json,
                 negative_keywords_json,is_active,created_at,updated_at
               ) VALUES(
                 'APP','Flame Retardant','["APP flame retardant","APP"]',
                 '["polymer flame retardant","flame retardant additive"]',
                 '["engineering plastics","wire and cable","polymer compounding","masterbatch"]',
                 '["flame retardant distributor","engineering plastics compounder"]',
                 '[]',1,?,?
               )""",
            (now, now),
        )
        self.conn.execute("DELETE FROM prospect_product_matches WHERE candidate_id=?", (pid,))
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id=?", (pid,))
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,
                 evidence_count,created_at,updated_at
               ) VALUES(
                 'PM-APP-STALE',?,'APP','strong',40,
                 '发现目标产品/精确同义词：APP',1,?,?
               )""",
            (pid, now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,
                 source_title,raw_text,confidence,created_at
               ) VALUES(
                 'PE-APP-STALE',?,'APP','website_page','https://alpha-promote.example/',
                 'homepage',?,0.8,?
               )""",
            (
                pid,
                "Polymer supplier. Credit App Request A Quote. "
                "Plastics, masterbatch and coatings.",
                now,
            ),
        )
        self.conn.commit()
        guard = PPS.promotion_guard(self.conn, pid)
        self.assertIn("APP", guard["ambiguous_match_revalidation"]["invalid_codes"])
        self.assertTrue(any("APP 历史强匹配" in x for x in guard["hard_blocks"]))
        self.assertFalse(guard["can_promote"])

        self.conn.execute(
            """UPDATE prospect_evidence
               SET raw_text=?
               WHERE id='PE-APP-STALE'""",
            (
                "Ammonium polyphosphate (APP) flame retardant for "
                "intumescent polymer coatings.",
            ),
        )
        self.conn.commit()
        guard2 = PPS.promotion_guard(self.conn, pid)
        self.assertNotIn("APP", guard2["ambiguous_match_revalidation"]["invalid_codes"])
        self.assertFalse(any("APP 历史强匹配" in x for x in guard2["hard_blocks"]))


    def test_supplier_peer_requires_override_reason(self):
        pid = self._candidate()
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='supplier_peer',review_priority=0,review_tier='low' WHERE id=?",
            (pid,),
        )
        self.conn.commit()
        guard = PPS.promotion_guard(self.conn, pid)
        self.assertFalse(guard["can_promote"])
        self.assertTrue(guard["can_override"])
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn, pid, actor="test")
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn, pid, actor="test", override=True, override_reason="no")
        result = PPS.promote_candidate(
            self.conn, pid, actor="test", override=True,
            override_reason="确认该同行存在特殊采购合作机会",
        )
        self.conn.commit()
        self.assertTrue(result["created"])
        self.assertTrue(result["override"])

    def test_low_priority_requires_override(self):
        pid = self._candidate()
        self.conn.execute(
            "UPDATE prospect_candidates SET review_priority=20,review_tier='low' WHERE id=?",
            (pid,),
        )
        self.conn.commit()
        guard = PPS.promotion_guard(self.conn, pid)
        self.assertTrue(any("优先级" in x for x in guard["override_blocks"]))
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn, pid, actor="test")

    def test_mixed_peer_requires_explicit_confirmation(self):
        pid = self._candidate()
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='mixed_peer_buyer',review_priority=65,review_tier='medium' WHERE id=?",
            (pid,),
        )
        self.conn.commit()
        guard = PPS.promotion_guard(self.conn, pid)
        self.assertTrue(guard["requires_mixed_confirmation"])
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn, pid, actor="test")
        result = PPS.promote_candidate(self.conn, pid, actor="test", confirm_mixed=True)
        self.conn.commit()
        self.assertTrue(result["created"])

    def test_existing_customer_contact_domain_stem_blocks_cross_tld_promotion(self):
        pid = self._candidate()
        now = db.now_str()
        # Reproduce the real validation failure: search title is generic, the candidate
        # website uses .in, while the historical CRM customer has no domain but has
        # an employee email on the same company stem under .com.
        self.conn.execute(
            """UPDATE prospect_candidates
               SET company_name='Antioxidant',normalized_name='antioxidant',
                   website='https://rchemine.in/',domain='rchemine.in'
               WHERE id=?""",
            (pid,),
        )
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,country,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?)""",
            ("CUS-RCHEM", "R Chemine Products Private Limited", "r chemine products", None, "印度", now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email)
               VALUES(?,?,?,?)""",
            ("CON-RCHEM", "CUS-RCHEM", "Raj", "raj@rchemine.com"),
        )
        self.conn.commit()

        with self.assertRaises(PPS.PromotionError) as ctx:
            PPS.promote_candidate(self.conn, pid, actor="test")
        self.assertIn("CUS-RCHEM", str(ctx.exception))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 1)
        candidate = self.conn.execute(
            "SELECT discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?", (pid,)
        ).fetchone()
        self.assertEqual(candidate["discovery_status"], "qualified")
        self.assertIsNone(candidate["crm_customer_id"])

    def test_promotion_rolls_back_if_event_creation_fails(self):
        pid = self._candidate()
        original = PPS.C.add_event
        PPS.C.add_event = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("event fail"))
        try:
            with self.assertRaises(RuntimeError):
                PPS.promote_candidate(self.conn, pid, actor="test")
        finally:
            PPS.C.add_event = original
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM crm_prospect_research_snapshots").fetchone()[0], 0)
        p = self.conn.execute(
            "SELECT discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?", (pid,)
        ).fetchone()
        self.assertNotEqual(p["discovery_status"], "promoted_to_crm")
        self.assertIsNone(p["crm_customer_id"])


if __name__ == "__main__":
    unittest.main()
