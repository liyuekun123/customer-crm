import os
import tempfile
import unittest

import db
import prospect_contact_service as PCS
import prospect_whatsapp_lookup as PWL


class ProspectWhatsAppLookupTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="prospect-wa-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO prospect_candidates(id,company_name,normalized_name,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("PRO-WA", "WA Prospect", "wa prospect", now, now),
        )
        self.conn.commit()
        self.old_create = PWL.WSC.create_phone_lookup
        self.old_get = PWL.WSC.phone_lookup
        self.old_conn = PWL.get_conn

    def tearDown(self):
        PWL.WSC.create_phone_lookup = self.old_create
        PWL.WSC.phone_lookup = self.old_get
        PWL.get_conn = self.old_conn
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_contact(self, phone="+880 1718 277 222", source_type="company_homepage"):
        return PCS.upsert_contact(
            self.conn,
            "PRO-WA",
            {
                "phone": phone,
                "source_type": source_type,
                "source_url": "https://example.com",
                "verification_status": "likely",
            },
        )

    def test_queue_sets_pending_job_without_inventing_whatsapp(self):
        c = self.add_contact()
        PWL.WSC.create_phone_lookup = lambda phone: {
            "ok": True, "id": "JOB-1", "phoneE164": "8801718277222",
            "state": "pending", "status": "pending", "registered": None,
        }
        result = PWL.queue_contact(self.conn, "PRO-WA", c["id"])
        self.conn.commit()
        row = dict(self.conn.execute("SELECT * FROM prospect_contacts WHERE id=?", (c["id"],)).fetchone())
        self.assertEqual(result["status"], "pending")
        self.assertEqual(row["wa_lookup_status"], "pending")
        self.assertEqual(row["wa_lookup_job_id"], "JOB-1")
        self.assertIsNone(row["whatsapp"])

    def test_registered_result_fills_whatsapp_and_audit_fields(self):
        c = self.add_contact()
        self.conn.execute(
            "UPDATE prospect_contacts SET wa_lookup_status='pending',wa_lookup_job_id='JOB-2' WHERE id=?",
            (c["id"],),
        )
        self.conn.commit()
        PWL.get_conn = lambda: db.get_conn(self.path)
        PWL.WSC.phone_lookup = lambda job_id: {
            "ok": True, "id": job_id, "phoneE164": "8801718277222",
            "state": "completed", "status": "registered", "registered": True,
            "result": {"source": "whatsapp_web", "verification": "chat_identity"},
        }
        out = PWL.sync_pending()
        row = dict(self.conn.execute("SELECT * FROM prospect_contacts WHERE id=?", (c["id"],)).fetchone())
        self.assertEqual(out["completed"], 1)
        self.assertEqual(row["wa_lookup_status"], "registered")
        self.assertEqual(row["whatsapp"], "+8801718277222")
        self.assertEqual(row["wa_lookup_source"], "whatsapp_web")
        self.assertTrue(row["wa_checked_at"])

    def test_registered_result_updates_exact_promoted_crm_contact(self):
        c = self.add_contact()
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,created_at,updated_at) VALUES(?,?,?,?)",
            ("CUS-WA", "WA Prospect", now, now),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET crm_customer_id='CUS-WA' WHERE id='PRO-WA'"
        )
        marker = f"Prospect PRO-WA / contact {c['id']} / https://example.com"
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,phone,whatsapp,source,notes)
               VALUES(?,?,?,?,?,?,?)""",
            ("CON-WA", "CUS-WA", "Gateway", "+8801718277222", None, "Prospect Discovery", marker),
        )
        self.conn.execute(
            "UPDATE prospect_contacts SET wa_lookup_status='pending',wa_lookup_job_id='JOB-PROMO' WHERE id=?",
            (c["id"],),
        )
        self.conn.commit()
        PWL.get_conn = lambda: db.get_conn(self.path)
        PWL.WSC.phone_lookup = lambda job_id: {
            "ok": True, "id": job_id, "phoneE164": "8801718277222",
            "state": "completed", "status": "registered", "registered": True,
            "result": {"source": "whatsapp_web", "verification": "chat_identity"},
        }
        out = PWL.sync_pending()
        formal = self.conn.execute("SELECT whatsapp FROM contacts WHERE id='CON-WA'").fetchone()
        self.assertEqual(formal["whatsapp"], "+8801718277222")
        self.assertEqual(out["items"][0]["promoted_contact_ids"], ["CON-WA"])

    def test_old_lookup_is_ignored_after_phone_changes(self):
        c = self.add_contact()
        self.conn.execute(
            "UPDATE prospect_contacts SET wa_lookup_status='pending',wa_lookup_job_id='JOB-3',phone='+8801999999999' WHERE id=?",
            (c["id"],),
        )
        self.conn.commit()
        PWL.get_conn = lambda: db.get_conn(self.path)
        PWL.WSC.phone_lookup = lambda job_id: {
            "ok": True, "id": job_id, "phoneE164": "8801718277222",
            "state": "completed", "status": "registered", "registered": True,
            "result": {"source": "whatsapp_web"},
        }
        out = PWL.sync_pending()
        row = dict(self.conn.execute("SELECT * FROM prospect_contacts WHERE id=?", (c["id"],)).fetchone())
        self.assertEqual(out["items"][0]["status"], "stale_ignored")
        self.assertEqual(row["wa_lookup_status"], "not_checked")
        self.assertIsNone(row["wa_lookup_job_id"])
        self.assertIsNone(row["whatsapp"])

    def test_bounce_lookup_candidates_require_promoted_accepted_official_international_contact(self):
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,created_at,updated_at) VALUES(?,?,?,?)",
            ("CUS-WA", "WA Prospect", now, now),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET crm_customer_id='CUS-WA' WHERE id='PRO-WA'"
        )
        good = PCS.upsert_contact(
            self.conn,
            "PRO-WA",
            {
                "name": "Buyer",
                "phone": "+8801718277222",
                "source_type": "company_contact_page",
                "source_url": "https://example.com/contact",
                "verification_status": "accepted",
                "role_type": "procurement",
                "is_fallback": 1,
            },
        )
        local = PCS.upsert_contact(
            self.conn,
            "PRO-WA",
            {
                "name": "Local",
                "phone": "01718277223",
                "source_type": "company_contact_page",
                "verification_status": "accepted",
            },
        )
        manual = PCS.upsert_contact(
            self.conn,
            "PRO-WA",
            {
                "name": "Manual",
                "phone": "+8801718277224",
                "source_type": "manual",
                "verification_status": "accepted",
            },
        )
        marker = f"Prospect PRO-WA / contact {good['id']} / https://example.com/contact"
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,phone,source,notes,is_do_not_send
               ) VALUES(?,?,?,?,?,?,0)""",
            ("CON-GOOD","CUS-WA","Buyer","+8801718277222","Prospect Discovery",marker),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,phone,source,notes,is_do_not_send
               ) VALUES(?,?,?,?,?,?,0)""",
            (
                "CON-LOCAL","CUS-WA","Local","01718277223","Prospect Discovery",
                f"Prospect PRO-WA / contact {local['id']} / https://example.com/contact",
            ),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,phone,source,notes,is_do_not_send
               ) VALUES(?,?,?,?,?,?,0)""",
            (
                "CON-MANUAL","CUS-WA","Manual","+8801718277224","Prospect Discovery",
                f"Prospect PRO-WA / contact {manual['id']} / https://example.com",
            ),
        )
        self.conn.commit()

        rows = PWL.bounce_lookup_candidates(self.conn, "CUS-WA")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["formal_contact_id"], "CON-GOOD")
        self.assertEqual(rows[0]["prospect_contact_id"], good["id"])
        self.assertEqual(rows[0]["phone_e164"], "+8801718277222")
        self.assertEqual(rows[0]["source_type"], "company_contact_page")

        self.conn.execute(
            "UPDATE contacts SET is_do_not_send=1 WHERE id='CON-GOOD'"
        )
        self.conn.commit()
        self.assertEqual(PWL.bounce_lookup_candidates(self.conn, "CUS-WA"), [])

    def test_auto_lookup_requires_official_source_and_explicit_country_code(self):
        official = dict(self.add_contact())
        self.assertTrue(PWL.auto_eligible(official))
        manual = dict(official)
        manual["source_type"] = "manual"
        self.assertFalse(PWL.auto_eligible(manual))
        local = dict(official)
        local["phone"] = "01718 277 222"
        self.assertFalse(PWL.auto_eligible(local))

    def test_candidate_lookup_candidates_allow_only_same_domain_official_phone(self):
        self.conn.execute(
            """UPDATE prospect_candidates
               SET domain='example.com',website='https://example.com/' WHERE id='PRO-WA'"""
        )
        good = PCS.upsert_contact(
            self.conn, "PRO-WA", {
                "phone": "+8801718277222", "source_type": "company_contact_page",
                "source_url": "https://example.com/contact", "verification_status": "discovered",
                "confidence": .45, "is_gateway": 1,
            },
        )
        PCS.upsert_contact(
            self.conn, "PRO-WA", {
                "phone": "+8801718277223", "source_type": "company_contact_page",
                "source_url": "https://directory.example.net/acme", "verification_status": "discovered",
                "confidence": .9,
            },
        )
        PCS.upsert_contact(
            self.conn, "PRO-WA", {
                "phone": "+8801718277224", "source_type": "manual",
                "source_url": "https://example.com/contact", "verification_status": "discovered",
                "confidence": .9,
            },
        )
        self.conn.commit()
        rows = PWL.candidate_lookup_candidates(self.conn, "PRO-WA")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["prospect_contact_id"], good["id"])
        self.assertEqual(rows[0]["phone_e164"], "+8801718277222")
        self.assertTrue(rows[0]["is_gateway"])

    def test_registered_pre_promotion_gateway_wakes_held_prospect_without_outbox(self):
        now = db.now_str()
        self.conn.execute(
            """UPDATE prospect_candidates
               SET domain='example.com',website='https://example.com/',
                   discovery_status='on_hold',buyer_fit='target_buyer',
                   contact_research_status='review_triaged',
                   contact_research_outcome='wa_lookup_pending',
                   next_contact_review_at='2026-11-01 10:00:00',hold_reason='waiting wa'
               WHERE id='PRO-WA'"""
        )
        pc = PCS.upsert_contact(
            self.conn, "PRO-WA", {
                "phone": "+8801718277222", "whatsapp": "+8801718277222",
                "wa_lookup_status": "registered",
                "source_type": "company_contact_page",
                "source_url": "https://example.com/contact",
                "verification_status": "discovered", "role_type": "unknown",
                "confidence": .45,
            },
        )
        self.conn.execute(
            """UPDATE prospect_contacts
               SET whatsapp='+8801718277222',wa_lookup_status='registered',updated_at=?
               WHERE id=?""",
            (now, pc["id"]),
        )
        self.conn.commit()
        e0 = self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        w0 = self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0]

        out = PWL.activate_registered_prospect_gateway(self.conn, pc["id"])
        self.conn.commit()
        self.assertTrue(out["activated"])
        self.assertTrue(out["gateway_only"])
        contact = self.conn.execute(
            "SELECT * FROM prospect_contacts WHERE id=?", (pc["id"],)
        ).fetchone()
        self.assertEqual(contact["verification_status"], "accepted")
        self.assertEqual(contact["is_gateway"], 1)
        self.assertEqual(contact["role_type"], "general")
        candidate = self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-WA'"
        ).fetchone()
        self.assertNotEqual(candidate["discovery_status"], "on_hold")
        self.assertIsNone(candidate["next_contact_review_at"])
        self.assertIsNone(candidate["hold_reason"])
        self.assertEqual(candidate["contact_research_outcome"], "wa_registered_gateway")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], e0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], w0)

    def test_gate_recovery_lookup_can_probe_discovered_official_phone_before_send_acceptance(self):
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,created_at,updated_at) VALUES(?,?,?,?)",
            ("CUS-REC", "Recovery Co", now, now),
        )
        self.conn.execute(
            """UPDATE prospect_candidates
               SET crm_customer_id='CUS-REC',domain='example.com',website='https://example.com/'
               WHERE id='PRO-WA'"""
        )
        pc = PCS.upsert_contact(
            self.conn, "PRO-WA", {
                "phone": "+8801718277222",
                "source_type": "company_contact_page",
                "source_url": "https://example.com/contact",
                "verification_status": "discovered",
                "confidence": .45,
            },
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,phone,is_do_not_send,source,verify_result,verify_note,notes
               ) VALUES('CON-REC','CUS-REC',NULL,'+8801718277222',1,
                        'Agent官网研究:https://example.com/contact','待核验',
                        'Agent官网研究候选；自动核验通过前禁止外发','【Agent官网联系人候选】')"""
        )
        self.conn.commit()

        recovery = PWL.recovery_lookup_candidates(self.conn, "CUS-REC")
        self.assertEqual(len(recovery), 1)
        self.assertEqual(recovery[0]["prospect_contact_id"], pc["id"])
        self.assertEqual(recovery[0]["phone_e164"], "+8801718277222")
        self.assertEqual(PWL.bounce_lookup_candidates(self.conn, "CUS-REC"), [])

        stamp = db.now_str()
        self.conn.execute(
            """UPDATE prospect_contacts
               SET whatsapp='+8801718277222',wa_lookup_status='registered',
                   wa_checked_at=?,wa_lookup_source='test_bridge',updated_at=?
               WHERE id=?""",
            (stamp, stamp, pc["id"]),
        )
        activated = PWL.activate_registered_official_gateway(self.conn, pc["id"])
        self.assertTrue(activated["activated"])
        formal = dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-REC'"
        ).fetchone())
        self.assertEqual(formal["whatsapp"], "+8801718277222")
        self.assertEqual(formal["is_do_not_send"], 0)
        self.assertEqual(formal["verify_result"], "通过")
        self.assertEqual(formal["role_class"], "sales_referral")
        prospect = dict(self.conn.execute(
            "SELECT * FROM prospect_contacts WHERE id=?", (pc["id"],)
        ).fetchone())
        self.assertEqual(prospect["verification_status"], "accepted")
        self.assertEqual(prospect["is_gateway"], 1)
        self.assertEqual(prospect["role_type"], "general")

    def test_registered_official_gateway_preserves_manual_dnd(self):
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,created_at,updated_at) VALUES(?,?,?,?)",
            ("CUS-DND", "DND Co", now, now),
        )
        self.conn.execute(
            """UPDATE prospect_candidates
               SET crm_customer_id='CUS-DND',domain='example.com',website='https://example.com/'
               WHERE id='PRO-WA'"""
        )
        pc = PCS.upsert_contact(
            self.conn, "PRO-WA", {
                "phone": "+8801718277222", "whatsapp": "+8801718277222",
                "wa_lookup_status": "registered",
                "source_type": "company_homepage", "source_url": "https://example.com/",
                "verification_status": "discovered",
            },
        )
        self.conn.execute(
            """UPDATE prospect_contacts SET wa_lookup_status='registered',whatsapp='+8801718277222'
               WHERE id=?""", (pc["id"],)
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,phone,is_do_not_send,source,notes)
               VALUES('CON-DND','CUS-DND','Manual DND','+8801718277222',1,'Manual','user DND')"""
        )
        activated = PWL.activate_registered_official_gateway(self.conn, pc["id"])
        self.assertFalse(activated["activated"])
        self.assertEqual(activated["preserved_manual_dnd_ids"], ["CON-DND"])
        formal = self.conn.execute("SELECT * FROM contacts WHERE id='CON-DND'").fetchone()
        self.assertEqual(formal["is_do_not_send"], 1)
        self.assertIsNone(formal["whatsapp"])



if __name__ == "__main__":
    unittest.main()
