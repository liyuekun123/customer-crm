import os
import tempfile
import unittest

import db
import email_bounce_service as EBS


class UnparsedBounceCRMTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="crm-unparsed-bounce-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db()
        conn = db.get_conn()
        conn.execute("INSERT INTO customers(id,name,excluded) VALUES('CUS-TEST','Test Buyer',0)")
        conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,is_primary,is_fallback,is_do_not_send,verify_result)
               VALUES('CON-TEST','CUS-TEST','Buyer','buyer@example.com',1,0,0,'通过')"""
        )
        conn.execute(
            """INSERT INTO email_outbox(
                   id,customer_id,contact_id,to_addr,subject,status,approval_status,
                   smtp_message_id,sent_at,needs_attention,bounced_recipients_json
               ) VALUES(
                   'EML-TEST','CUS-TEST','CON-TEST','buyer@example.com','Hello',
                   'sent','approved','<original-1@luokechem.com>','2026-09-25 16:20:31',0,'[]'
               )"""
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        db.DB_PATH = self.old_db
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_crm_permanence_classifier_is_fail_closed(self):
        permanent = EBS.classify_permanent_bounce({
            "action": "failed",
            "status_code": "5.1.1",
            "diagnostic": "smtp; 550 no such user",
        })
        self.assertTrue(permanent["permanent"])
        self.assertEqual(permanent["reason"], "enhanced_status_5xx")

        temporary = EBS.classify_permanent_bounce({
            "action": "failed",
            "status_code": "4.2.0",
            "diagnostic": "smtp; 450 mailbox busy",
        })
        self.assertFalse(temporary["permanent"])
        self.assertEqual(temporary["classification"], "temporary")

        diagnostic = EBS.classify_permanent_bounce({
            "action": "failed",
            "status_code": "",
            "diagnostic": "smtp; 550 user unknown",
        })
        self.assertTrue(diagnostic["permanent"])
        self.assertEqual(diagnostic["reason"], "permanent_diagnostic")

        unknown = EBS.classify_permanent_bounce({
            "action": "delayed",
            "status_code": "5.1.1",
            "diagnostic": "",
        })
        self.assertFalse(unknown["permanent"])
        self.assertEqual(unknown["classification"], "unconfirmed")

    def test_same_customer_accepted_email_selector_is_strict_and_ranked(self):
        contacts = [
            {
                "id": "CON-BOUNCED",
                "email": "old@example.com",
                "verify_result": "通过",
                "is_do_not_send": 0,
                "email_status": "",
                "is_primary": 1,
                "is_fallback": 1,
                "role_class": "采购",
            },
            {
                "id": "CON-PENDING",
                "email": "pending@example.com",
                "verify_result": "待核验",
                "is_do_not_send": 0,
                "email_status": "",
                "is_primary": 0,
                "is_fallback": 1,
                "role_class": "采购",
            },
            {
                "id": "CON-HISTORY-BOUNCE",
                "email": "history@example.com",
                "verify_result": "通过",
                "is_do_not_send": 0,
                "email_status": "",
                "is_primary": 0,
                "is_fallback": 1,
                "role_class": "采购",
            },
            {
                "id": "CON-PRIMARY",
                "email": "primary@example.com",
                "verify_result": "通过",
                "is_do_not_send": 0,
                "email_status": "",
                "is_primary": 1,
                "is_fallback": 0,
                "role_class": "采购",
            },
            {
                "id": "CON-FALLBACK-RD",
                "email": "fallback-rd@example.com",
                "verify_result": "通过",
                "is_do_not_send": 0,
                "email_status": "",
                "is_primary": 0,
                "is_fallback": 1,
                "role_class": "R&D",
            },
            {
                "id": "CON-FALLBACK-BUYER",
                "email": "fallback-buyer@example.com",
                "verify_result": "通过",
                "is_do_not_send": 0,
                "email_status": "",
                "is_primary": 0,
                "is_fallback": 1,
                "role_class": "采购",
            },
        ]
        selected = EBS.select_accepted_email_from_contacts(
            contacts,
            bounced_email="old@example.com",
            historical_bounced_emails={"history@example.com"},
        )
        self.assertEqual(selected["status"], "accepted_email_found")
        self.assertEqual(selected["contact"]["id"], "CON-FALLBACK-BUYER")
        self.assertEqual(
            selected["candidate_ids"],
            ["CON-FALLBACK-BUYER", "CON-FALLBACK-RD", "CON-PRIMARY"],
        )

        preferred = EBS.select_accepted_email_from_contacts(
            contacts,
            bounced_email="old@example.com",
            preferred_contact_id="CON-PRIMARY",
            historical_bounced_emails={"history@example.com"},
        )
        self.assertEqual(preferred["contact"]["id"], "CON-PRIMARY")

    def test_official_general_email_selector_uses_existing_evidence_only(self):
        contacts = [
            {
                "id": "CON-INFO",
                "email": "info@acme.com",
                "source": "Prospect Discovery / company_homepage",
                "role_class": "general",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-CONTACT",
                "email": "contact@acme.com",
                "source": "Agent官网研究:https://acme.com/contact",
                "role_class": "general",
                "verify_result": "待核验",
                "verify_note": "Agent官网研究候选；自动核验通过前禁止外发",
                "is_do_not_send": 1,
                "email_status": "",
            },
            {
                "id": "CON-SALES",
                "email": "sales@acme.com",
                "source": "Prospect Discovery / company_contact_page",
                "role_class": "sales_referral",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-MANUAL",
                "email": "office@acme.com",
                "source": "manual",
                "role_class": "general",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-OTHER-DOMAIN",
                "email": "hello@other.com",
                "source": "Prospect Discovery / company_homepage",
                "role_class": "general",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
        ]
        selected = EBS.select_official_general_email_from_contacts(
            contacts,
            customer_domain="https://www.acme.com",
            bounced_email="old@acme.com",
        )
        self.assertEqual(selected["status"], "official_general_email_found")
        self.assertEqual(
            selected["candidate_ids"], ["CON-INFO", "CON-CONTACT"]
        )
        self.assertEqual(selected["contact"]["id"], "CON-INFO")
        self.assertEqual(selected["rule"], "official-general-email-v1")

    def test_general_selector_excludes_historical_bounce_and_manual_dnd(self):
        contacts = [
            {
                "id": "CON-HIST",
                "email": "info@acme.com",
                "source": "Prospect Discovery / company_homepage",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-DND",
                "email": "contact@acme.com",
                "source": "Prospect Discovery / company_contact_page",
                "verify_result": "",
                "is_do_not_send": 1,
                "email_status": "",
            },
        ]
        selected = EBS.select_official_general_email_from_contacts(
            contacts,
            customer_domain="acme.com",
            bounced_email="old@acme.com",
            historical_bounced_emails={"info@acme.com"},
        )
        self.assertEqual(selected["status"], "no_official_general_email")
        self.assertEqual(selected["candidate_ids"], [])

    def test_official_business_email_selector_prioritizes_procurement(self):
        contacts = [
            {
                "id": "CON-SALES",
                "email": "sales@acme.com",
                "source": "Prospect Discovery / company_contact_page",
                "role_class": "sales_referral",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-PROC",
                "email": "procurement@acme.com",
                "source": "Prospect Discovery / company_contact_page",
                "role_class": "采购",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-SOURCING",
                "email": "sourcing@acme.com",
                "source": "Agent官网研究:https://acme.com/contact",
                "role_class": "采购",
                "verify_result": "待核验",
                "verify_note": "Agent官网研究候选；自动核验通过前禁止外发",
                "is_do_not_send": 1,
                "email_status": "",
            },
            {
                "id": "CON-INFO",
                "email": "info@acme.com",
                "source": "Prospect Discovery / company_homepage",
                "role_class": "general",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-MANUAL",
                "email": "purchasing@acme.com",
                "source": "manual",
                "role_class": "采购",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
        ]
        selected = EBS.select_official_business_email_from_contacts(
            contacts,
            customer_domain="acme.com",
            bounced_email="old@acme.com",
        )
        self.assertEqual(selected["status"], "official_business_email_found")
        self.assertEqual(
            selected["candidate_ids"],
            ["CON-PROC", "CON-SOURCING", "CON-SALES"],
        )
        self.assertEqual(selected["contact"]["id"], "CON-PROC")
        self.assertEqual(selected["rule"], "official-business-email-v1")

    def test_business_selector_excludes_historical_bounce_other_domain_and_manual_dnd(self):
        contacts = [
            {
                "id": "CON-HIST-SALES",
                "email": "sales@acme.com",
                "source": "Prospect Discovery / company_contact_page",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-OTHER",
                "email": "procurement@other.com",
                "source": "Prospect Discovery / company_contact_page",
                "verify_result": "",
                "is_do_not_send": 0,
                "email_status": "",
            },
            {
                "id": "CON-DND-BUYER",
                "email": "buyer@acme.com",
                "source": "Prospect Discovery / company_contact_page",
                "verify_result": "",
                "is_do_not_send": 1,
                "email_status": "",
            },
        ]
        selected = EBS.select_official_business_email_from_contacts(
            contacts,
            customer_domain="acme.com",
            bounced_email="old@acme.com",
            historical_bounced_emails={"sales@acme.com"},
        )
        self.assertEqual(selected["status"], "no_official_business_email")
        self.assertEqual(selected["candidate_ids"], [])

    def test_accepted_whatsapp_requires_real_existing_evidence(self):
        conn = db.get_conn()
        now = "2026-09-25 16:00:00"
        conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,crm_customer_id,created_at,updated_at
               ) VALUES('PRO-WA-EV','WA Evidence','wa evidence','CUS-TEST',?,?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,phone,whatsapp,wa_lookup_status,
                 wa_checked_at,wa_lookup_source,source_type,verification_status,
                 created_at,updated_at
               ) VALUES(
                 'PCO-WA-REG','PRO-WA-EV','Registered','+15550000002',
                 '+15550000002','registered',?,'whatsapp_web',
                 'company_homepage','accepted',?,?
               )""",
            (now, now, now),
        )
        conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,whatsapp,is_primary,is_fallback,
                 is_do_not_send,role_class,notes
               ) VALUES
               ('CON-WA-IN','CUS-TEST','Inbound','+15550000001',0,0,0,'其他',NULL),
               ('CON-WA-REG','CUS-TEST','Registered','+15550000002',0,1,0,'采购',
                'Prospect PRO-WA-EV / contact PCO-WA-REG / https://example.com'),
               ('CON-WA-SENT','CUS-TEST','Sent','+15550000003',1,0,0,'老板',NULL),
               ('CON-WA-PLAIN','CUS-TEST','Plain','+15550000004',1,1,0,'采购',NULL),
               ('CON-WA-DND','CUS-TEST','DND','+15550000005',1,1,1,'采购',NULL)"""
        )
        conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,message_type,body,match_status,
                 customer_id,contact_id,created_at,updated_at
               ) VALUES
               ('WIN-EV','+15550000001','msg-in','inbound','text','hello','imported',
                'CUS-TEST','CON-WA-IN',?,?),
               ('WIN-DND','+15550000005','msg-dnd','inbound','text','hello','imported',
                'CUS-TEST','CON-WA-DND',?,?)""",
            (now, now, now, now),
        )
        conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,contact_id,recipient_name,phone_e164,message,
                 send_at_beijing,status,approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'WAO-EV','CUS-TEST','CON-WA-SENT','Sent','+15550000003','hello',
                 ?,'sent','approved','hash-wa-ev',?,?
               )""",
            (now, now, now),
        )
        conn.commit()

        selected = EBS.select_accepted_whatsapp_candidate(conn, "CUS-TEST")
        self.assertEqual(selected["status"], "accepted_whatsapp_found")
        self.assertEqual(selected["contact"]["id"], "CON-WA-IN")
        self.assertEqual(
            selected["candidate_ids"],
            ["CON-WA-IN", "CON-WA-REG", "CON-WA-SENT"],
        )
        self.assertEqual(selected["evidence"]["kind"], "imported_inbound")
        self.assertEqual(selected["rule"], "accepted-whatsapp-v1")
        conn.close()

    def test_accepted_whatsapp_does_not_treat_plain_phone_or_pending_lookup_as_accepted(self):
        conn = db.get_conn()
        now = "2026-09-25 16:00:00"
        conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,crm_customer_id,created_at,updated_at
               ) VALUES('PRO-WA-PENDING','WA Pending','wa pending','CUS-TEST',?,?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,phone,whatsapp,wa_lookup_status,
                 source_type,verification_status,created_at,updated_at
               ) VALUES(
                 'PCO-WA-PENDING','PRO-WA-PENDING','Pending','+15550000006',
                 '+15550000006','pending','company_homepage','accepted',?,?
               )""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,phone,whatsapp,is_do_not_send,notes
               ) VALUES
               ('CON-PHONE-ONLY','CUS-TEST','Phone only','+15550000007',NULL,0,NULL),
               ('CON-WA-PENDING','CUS-TEST','Pending','+15550000006',
                '+15550000006',0,
                'Prospect PRO-WA-PENDING / contact PCO-WA-PENDING / https://example.com')"""
        )
        conn.commit()
        selected = EBS.select_accepted_whatsapp_candidate(conn, "CUS-TEST")
        self.assertEqual(selected["status"], "no_accepted_whatsapp")
        self.assertEqual(selected["candidate_ids"], [])
        conn.close()

    def test_ingest_bounce_only_records_already_accepted_fallback(self):
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_fallback,is_do_not_send,
                 verify_result,email_status,role_class
               ) VALUES
               ('CON-PENDING','CUS-TEST','Pending','pending@example.com',0,1,0,
                '待核验','', '采购'),
               ('CON-ACCEPTED','CUS-TEST','Accepted','accepted@example.com',0,0,0,
                '通过','', '采购')"""
        )
        result = EBS.ingest_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "119",
            "recipient": "buyer@example.com",
            "action": "failed",
            "status_code": "5.1.1",
            "diagnostic": "smtp; 550 no such user",
            "original_message_id": "<original-1@luokechem.com>",
            "original_subject": "Hello",
            "bounced_at": "2026-09-25 16:20:27",
            "original_recipient_confirmed": True,
        })
        conn.commit()
        self.assertEqual(result["fallback_contact_id"], "CON-ACCEPTED")
        row = conn.execute(
            "SELECT fallback_contact_id FROM email_bounces WHERE id=?",
            (result["id"],),
        ).fetchone()
        self.assertEqual(row["fallback_contact_id"], "CON-ACCEPTED")
        conn.close()

    def test_confirmed_5xx_bounce_still_applies_permanent_recovery_evidence(self):
        conn = db.get_conn()
        result = EBS.ingest_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "120",
            "recipient": "buyer@example.com",
            "action": "failed",
            "status_code": "5.1.1",
            "diagnostic": "smtp; 550 no such user",
            "original_message_id": "<original-1@luokechem.com>",
            "original_subject": "Hello",
            "bounced_at": "2026-09-25 16:20:28",
            "original_recipient_confirmed": True,
        })
        conn.commit()

        self.assertTrue(result["permanent"])
        self.assertEqual(result["permanence_rule_version"], EBS.PERMANENCE_RULE_VERSION)
        self.assertTrue(result["recipient_invalid"])
        self.assertEqual(result["match_status"], "applied")

        contact = dict(conn.execute(
            "SELECT * FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 1)
        self.assertEqual(contact["verify_result"], "退信")
        self.assertEqual(contact["email_status"], "bounce")

        outbox = dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertEqual(outbox["delivery_status"], "bounced")
        self.assertEqual(outbox["needs_attention"], 1)

        event = conn.execute(
            """SELECT * FROM events
               WHERE customer_id='CUS-TEST' AND event_type='退信'"""
        ).fetchone()
        self.assertIsNotNone(event)
        self.assertEqual(event["bounce_addr"], "buyer@example.com")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM email_bounces"
        ).fetchone()[0], 1)
        conn.close()

    def test_temporary_bounce_marks_delivery_not_contact(self):
        conn = db.get_conn()
        result = EBS.ingest_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "122",
            "recipient": "buyer@example.com",
            "action": "failed",
            "status_code": "4.2.0",
            "diagnostic": "smtp; 450 mailbox busy",
            "original_message_id": "<original-1@luokechem.com>",
            "original_subject": "Hello",
            "bounced_at": "2026-09-25 16:20:30",
        })
        conn.commit()

        self.assertFalse(result["permanent"])
        self.assertEqual(result["match_status"], "temporary_applied")
        contact = dict(conn.execute(
            "SELECT * FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")
        outbox = dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertEqual(outbox["delivery_status"],"temporary_delivery_failure")
        self.assertEqual(outbox["needs_attention"], 0)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM email_bounces"
        ).fetchone()[0], 0)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM email_temporary_delivery_failures"
        ).fetchone()[0],1)
        conn.close()

    def test_421_is_tracked_only_for_proven_original_message(self):
        conn=db.get_conn()
        original=dict(conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        item={
            "folder":"INBOX","imap_uidvalidity":"77","uid":"900",
            "recipient":"buyer@example.com","action":"failed","status_code":"",
            "diagnostic":"host example.com refused to talk to me: 421 Downstream server error",
            "original_recipient_confirmed":True,
            "original_message_id":"<original-1@luokechem.com>",
            "bounced_at":"2026-10-28 22:40:00",
        }
        first=EBS.ingest_bounce(conn,item)
        self.assertFalse(first["permanent"])
        self.assertTrue(first["temporary_observed"])
        self.assertEqual(first["permanence_classification"],"temporary")
        EBS.ingest_bounce(conn,item)
        saved=conn.execute(
            "SELECT recipient,smtp_reply_code,occurred_at FROM email_temporary_delivery_failures"
        ).fetchall()
        self.assertEqual(len(saved),1)
        self.assertEqual(tuple(saved[0]),(
            "buyer@example.com","421","2026-10-28 22:40:00"))
        fake=EBS.ingest_bounce(conn,{
            **item,"uid":"901","original_message_id":"<unknown@fake.test>"
        })
        self.assertFalse(fake["temporary_observed"])
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM email_temporary_delivery_failures").fetchone()[0],1)
        self.assertEqual(dict(conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-TEST'"
        ).fetchone()),original)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM email_bounces").fetchone()[0],0)
        conn.close()

    def test_unconfirmed_upstream_bounce_is_downgraded_to_review(self):
        conn = db.get_conn()
        result = EBS.ingest_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "121",
            "recipient": "buyer@example.com",
            "action": "delayed",
            "status_code": "5.1.1",
            "diagnostic": "",
            "original_message_id": "<original-1@luokechem.com>",
            "original_subject": "Hello",
            "bounced_at": "2026-09-25 16:20:29",
        })
        conn.commit()

        self.assertFalse(result["permanent"])
        self.assertEqual(result["permanence_classification"], "unconfirmed")
        self.assertEqual(result["match_status"], "needs_review")
        contact = dict(conn.execute(
            "SELECT * FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")
        outbox = dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertIsNone(outbox["delivery_status"])
        self.assertEqual(outbox["needs_attention"], 1)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM email_bounces"
        ).fetchone()[0], 0)
        conn.close()

    def test_header_only_bounce_is_review_only(self):
        conn = db.get_conn()
        result = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "123",
            "dsn_message_id": "<dsn-1@qiye.163.com>",
            "original_message_id": "<original-1@luokechem.com>",
            "bounced_at": "2026-09-25 16:20:32",
            "transport_error": "FETCH no valid message",
        })
        conn.commit()

        self.assertEqual(result["match_status"], "needs_review")
        self.assertFalse(result["permanent"])

        contact = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-TEST'").fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")

        outbox = dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-TEST'").fetchone())
        self.assertEqual(outbox["needs_attention"], 1)
        self.assertIsNone(outbox["delivery_status"])
        self.assertEqual(outbox["bounced_recipients_json"], "[]")
        self.assertIn("未确认永久失败", outbox["last_bounce_reason"])

        event = dict(conn.execute(
            "SELECT * FROM events WHERE customer_id='CUS-TEST' AND event_type='退信待核实'"
        ).fetchone())
        self.assertEqual(event["direction"], "in")
        self.assertIn("未确认永久失败", event["summary"])

        notice = dict(conn.execute(
            "SELECT * FROM crm_notifications WHERE kind='email_bounce_unparsed'"
        ).fetchone())
        self.assertEqual(notice["outbox_id"], "EML-TEST")
        self.assertEqual(notice["customer_id"], "CUS-TEST")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0], 0)
        conn.close()

    def test_unparsed_bounce_creates_one_retry_state_and_duplicate_does_not_spam(self):
        conn = db.get_conn()
        payload = {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "130",
            "dsn_message_id": "<dsn-130@qiye.163.com>",
            "original_message_id": "<original-1@luokechem.com>",
            "bounced_at": "2026-09-25 16:20:32",
            "transport_error": "FETCH no valid message",
        }
        first = EBS.ingest_unparsed_bounce(conn, payload)
        second = EBS.ingest_unparsed_bounce(conn, payload)
        conn.commit()

        self.assertEqual(first["retry_state"], "retry_scheduled")
        self.assertEqual(first["retry_count"], 0)
        self.assertFalse(first["duplicate_retry_state"])
        self.assertTrue(second["duplicate_retry_state"])
        self.assertEqual(first["unparsed_retry_id"], second["unparsed_retry_id"])

        retry = dict(conn.execute(
            "SELECT * FROM email_bounce_unparsed WHERE id=?",
            (first["unparsed_retry_id"],),
        ).fetchone())
        self.assertEqual(retry["state"], "retry_scheduled")
        self.assertEqual(retry["retry_count"], 0)
        import datetime
        created = datetime.datetime.fromisoformat(retry["created_at"])
        due = datetime.datetime.fromisoformat(retry["next_retry_at"])
        self.assertEqual(int((due - created).total_seconds()), 600)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounce_unparsed").fetchone()[0],
            1,
        )
        notice = conn.execute(
            """SELECT occurrence_count FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:130'"""
        ).fetchone()
        self.assertEqual(notice["occurrence_count"], 1)
        conn.close()

    def test_unparsed_retry_failure_ladder_is_10m_then_1h_then_6h_then_exhausted(self):
        conn = db.get_conn()
        result = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "131",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        rid = result["unparsed_retry_id"]

        first = EBS.record_unparsed_retry_failure(
            conn, rid, "still unparsed", now="2026-09-25 16:30:00"
        )
        self.assertEqual(first["retry_count"], 1)
        self.assertEqual(first["state"], "retry_scheduled")
        self.assertEqual(first["next_retry_at"], "2026-09-25 17:30:00")

        second = EBS.record_unparsed_retry_failure(
            conn, rid, "still unparsed", now="2026-09-25 17:30:00"
        )
        self.assertEqual(second["retry_count"], 2)
        self.assertEqual(second["state"], "retry_scheduled")
        self.assertEqual(second["next_retry_at"], "2026-09-25 23:30:00")

        third = EBS.record_unparsed_retry_failure(
            conn, rid, "still unparsed", now="2026-09-25 23:30:00"
        )
        conn.commit()
        self.assertEqual(third["retry_count"], 3)
        self.assertEqual(third["state"], "exhausted")
        self.assertIsNone(third["next_retry_at"])
        self.assertEqual(third["final_reason"], "still unparsed")

        notice = conn.execute(
            """SELECT title,occurrence_count,is_resolved FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:131'"""
        ).fetchone()
        self.assertEqual(notice["title"], "系统退信待核实（自动有限重试）")
        self.assertEqual(notice["occurrence_count"], 1)
        self.assertEqual(notice["is_resolved"], 0)

        contact = dict(conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")
        outbox = dict(conn.execute(
            "SELECT delivery_status FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertIsNone(outbox["delivery_status"])
        conn.close()

    def test_unparsed_retry_parsed_only_stores_evidence_without_business_application(self):
        conn = db.get_conn()
        result = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "132",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        rid = result["unparsed_retry_id"]
        parsed_record = {
            "uid": "132",
            "kind": "bounce",
            "bounces": [{
                "recipient": "buyer@example.com",
                "action": "failed",
                "status_code": "5.1.1",
                "diagnostic": "smtp; 550 user unknown",
                "original_message_id": "<original-1@luokechem.com>",
            }],
        }
        row = EBS.record_unparsed_retry_parsed(
            conn, rid, parsed_record, now="2026-09-25 16:30:00"
        )
        conn.commit()

        self.assertEqual(row["state"], "resolved_parsed")
        self.assertEqual(row["retry_count"], 1)
        self.assertEqual(row["resolved_kind"], "bounce")
        self.assertIsNone(row["next_retry_at"])
        self.assertIn("5.1.1", row["resolved_payload_json"])

        notice = conn.execute(
            """SELECT is_resolved FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:132'"""
        ).fetchone()
        self.assertEqual(notice["is_resolved"], 0)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0],
            0,
        )
        contact = dict(conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")
        outbox = dict(conn.execute(
            "SELECT delivery_status FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertIsNone(outbox["delivery_status"])
        conn.close()

    def test_due_retry_worker_fetches_exact_uid_and_only_resolves_evidence(self):
        import email_bounce_sync as EBSYNC

        conn = db.get_conn()
        result = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "133",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        conn.execute(
            """UPDATE email_bounce_unparsed
               SET next_retry_at='2026-09-25 16:30:00'
               WHERE id=?""",
            (result["unparsed_retry_id"],),
        )
        conn.commit()
        conn.close()

        calls = []
        original_scan = EBSYNC.EMC.bounce_scan
        def fake_scan(*, folder, after_uid, limit):
            calls.append((folder, after_uid, limit))
            return {
                "ok": True,
                "uidvalidity": "77",
                "records": [{
                    "uid": "133",
                    "kind": "bounce",
                    "bounces": [{
                        "recipient": "buyer@example.com",
                        "action": "failed",
                        "status_code": "5.1.1",
                        "diagnostic": "smtp; 550 user unknown",
                        "original_message_id": "<original-1@luokechem.com>",
                    }],
                }],
            }
        EBSYNC.EMC.bounce_scan = fake_scan
        try:
            summary = EBSYNC.retry_due_once(
                now="2026-09-25 16:30:00", limit=10
            )
        finally:
            EBSYNC.EMC.bounce_scan = original_scan

        self.assertEqual(calls, [("INBOX", 132, 1)])
        self.assertEqual(summary["due"], 1)
        self.assertEqual(summary["attempted"], 1)
        self.assertEqual(summary["resolved_parsed"], 1)
        self.assertEqual(summary["rescheduled"], 0)
        self.assertEqual(summary["exhausted"], 0)

        conn = db.get_conn()
        retry = dict(conn.execute(
            "SELECT * FROM email_bounce_unparsed WHERE id=?",
            (result["unparsed_retry_id"],),
        ).fetchone())
        self.assertEqual(retry["state"], "resolved_parsed")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0],
            0,
        )
        contact = dict(conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")
        conn.close()


    def test_legacy_unparsed_backfill_is_read_only_in_plan_and_idempotent_when_applied(self):
        conn = db.get_conn()
        EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "140",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        conn.execute("DELETE FROM email_bounce_unparsed")
        conn.commit()

        planned = EBS.backfill_legacy_unparsed_retries(conn, dry_run=True)
        self.assertEqual(planned["planned_count"], 1)
        self.assertEqual(planned["created_count"], 0)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounce_unparsed").fetchone()[0],
            0,
        )
        self.assertEqual(planned["planned"][0]["outbox_id"], "EML-TEST")
        self.assertEqual(planned["planned"][0]["customer_id"], "CUS-TEST")

        applied = EBS.backfill_legacy_unparsed_retries(conn, dry_run=False)
        self.assertEqual(applied["created_count"], 1)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounce_unparsed").fetchone()[0],
            1,
        )
        again = EBS.backfill_legacy_unparsed_retries(conn, dry_run=False)
        self.assertEqual(again["created_count"], 0)
        self.assertEqual(again["existing_count"], 1)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounce_unparsed").fetchone()[0],
            1,
        )
        conn.close()


    def test_final_classification_permanent_applies_existing_bounce_once(self):
        conn = db.get_conn()
        created = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "150",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        rid = created["unparsed_retry_id"]
        EBS.record_unparsed_retry_parsed(conn, rid, {
            "uid": "150",
            "kind": "bounce",
            "bounces": [{
                "recipient": "buyer@example.com",
                "action": "failed",
                "status_code": "5.1.1",
                "diagnostic": "smtp; 550 user unknown",
                "original_message_id": "<original-1@luokechem.com>",
                "bounced_at": "2026-09-25 16:30:00",
            }],
        }, now="2026-09-25 16:30:00")

        result = EBS.finalize_unparsed_retry(conn, rid)
        conn.commit()
        self.assertEqual(result["classification"], "permanent")
        self.assertEqual(result["state"], "classified_permanent")
        self.assertEqual(len(result["applied_bounce_ids"]), 1)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0],
            1,
        )
        contact = dict(conn.execute(
            "SELECT is_do_not_send,verify_result,email_status FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 1)
        self.assertEqual(contact["verify_result"], "退信")
        self.assertEqual(contact["email_status"], "bounce")
        outbox = dict(conn.execute(
            "SELECT delivery_status,needs_attention FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertEqual(outbox["delivery_status"], "bounced")
        self.assertEqual(outbox["needs_attention"], 1)
        notice = conn.execute(
            """SELECT is_resolved FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:150'"""
        ).fetchone()
        self.assertEqual(notice["is_resolved"], 1)

        again = EBS.finalize_unparsed_retry(conn, rid)
        conn.commit()
        self.assertTrue(again["idempotent"])
        self.assertFalse(again["applied"])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0],
            1,
        )
        conn.close()

    def test_final_classification_temporary_auto_closes_without_dnd(self):
        conn = db.get_conn()
        created = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "151",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        rid = created["unparsed_retry_id"]
        EBS.record_unparsed_retry_parsed(conn, rid, {
            "uid": "151",
            "kind": "bounce",
            "bounces": [{
                "recipient": "buyer@example.com",
                "action": "delayed",
                "status_code": "4.2.0",
                "diagnostic": "smtp; 450 mailbox busy",
                "original_message_id": "<original-1@luokechem.com>",
            }],
        }, now="2026-09-25 16:30:00")

        result = EBS.finalize_unparsed_retry(conn, rid)
        conn.commit()
        self.assertEqual(result["classification"], "temporary")
        self.assertEqual(result["state"], "classified_temporary")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0], 0
        )
        contact = dict(conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")
        outbox = dict(conn.execute(
            "SELECT needs_attention,delivery_status FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertEqual(outbox["needs_attention"], 0)
        self.assertIsNone(outbox["delivery_status"])
        notice = conn.execute(
            """SELECT is_resolved FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:151'"""
        ).fetchone()
        self.assertEqual(notice["is_resolved"], 1)
        conn.close()

    def test_final_classification_unrelated_closes_identity_mismatch(self):
        conn = db.get_conn()
        created = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "152",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        rid = created["unparsed_retry_id"]
        EBS.record_unparsed_retry_parsed(conn, rid, {
            "uid": "152",
            "kind": "bounce",
            "bounces": [{
                "recipient": "buyer@example.com",
                "action": "failed",
                "status_code": "5.1.1",
                "diagnostic": "smtp; 550 user unknown",
                "original_message_id": "<different-message@example.net>",
            }],
        }, now="2026-09-25 16:30:00")

        result = EBS.finalize_unparsed_retry(conn, rid)
        conn.commit()
        self.assertEqual(result["classification"], "unrelated")
        self.assertEqual(result["state"], "classified_unrelated")
        self.assertIn("Message-ID", result["reason"])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0], 0
        )
        contact = dict(conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")
        outbox = dict(conn.execute(
            "SELECT needs_attention FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertEqual(outbox["needs_attention"], 0)
        notice = conn.execute(
            """SELECT is_resolved FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:152'"""
        ).fetchone()
        self.assertEqual(notice["is_resolved"], 1)
        conn.close()

    def test_final_classification_unknown_is_only_class_that_stays_for_human(self):
        conn = db.get_conn()
        created = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "153",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        rid = created["unparsed_retry_id"]
        EBS.record_unparsed_retry_parsed(conn, rid, {
            "uid": "153",
            "kind": "bounce",
            "bounces": [{
                "recipient": "buyer@example.com",
                "action": "delayed",
                "status_code": "5.1.1",
                "diagnostic": "",
                "original_message_id": "<original-1@luokechem.com>",
            }],
        }, now="2026-09-25 16:30:00")

        result = EBS.finalize_unparsed_retry(conn, rid)
        conn.commit()
        self.assertEqual(result["classification"], "unknown")
        self.assertEqual(result["state"], "classified_unknown")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0], 0
        )
        contact = dict(conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-TEST'"
        ).fetchone())
        self.assertEqual(contact["is_do_not_send"], 0)
        self.assertEqual(contact["verify_result"], "通过")
        outbox = dict(conn.execute(
            "SELECT needs_attention,delivery_status FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertEqual(outbox["needs_attention"], 1)
        self.assertIsNone(outbox["delivery_status"])
        notice = dict(conn.execute(
            """SELECT title,is_resolved,occurrence_count FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:153'"""
        ).fetchone())
        self.assertEqual(notice["title"], "系统退信最终分类仍未知")
        self.assertEqual(notice["is_resolved"], 0)
        self.assertEqual(notice["occurrence_count"], 2)
        conn.close()

    def test_exhausted_finalization_is_unknown_only_after_classifier_runs(self):
        conn = db.get_conn()
        created = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "154",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "body unreadable",
        })
        rid = created["unparsed_retry_id"]
        EBS.record_unparsed_retry_failure(
            conn, rid, "body unreadable", now="2026-09-25 16:30:00"
        )
        EBS.record_unparsed_retry_failure(
            conn, rid, "body unreadable", now="2026-09-25 17:30:00"
        )
        EBS.record_unparsed_retry_failure(
            conn, rid, "body unreadable", now="2026-09-25 23:30:00"
        )
        before = conn.execute(
            """SELECT title,occurrence_count FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:154'"""
        ).fetchone()
        self.assertEqual(before["title"], "系统退信待核实（自动有限重试）")
        self.assertEqual(before["occurrence_count"], 1)

        result = EBS.finalize_unparsed_retry(conn, rid)
        conn.commit()
        self.assertEqual(result["classification"], "unknown")
        notice = conn.execute(
            """SELECT title,occurrence_count,is_resolved FROM crm_notifications
               WHERE dedupe_key='email-bounce-unparsed:INBOX:77:154'"""
        ).fetchone()
        self.assertEqual(notice["title"], "系统退信最终分类仍未知")
        self.assertEqual(notice["occurrence_count"], 2)
        self.assertEqual(notice["is_resolved"], 0)
        conn.close()


    def test_finalization_worker_consumes_resolved_parsed_row(self):
        import email_bounce_sync as EBSYNC

        conn = db.get_conn()
        created = EBS.ingest_unparsed_bounce(conn, {
            "folder": "INBOX",
            "imap_uidvalidity": "77",
            "uid": "155",
            "original_message_id": "<original-1@luokechem.com>",
            "transport_error": "parse failed",
        })
        rid = created["unparsed_retry_id"]
        EBS.record_unparsed_retry_parsed(conn, rid, {
            "uid": "155",
            "kind": "bounce",
            "bounces": [{
                "recipient": "buyer@example.com",
                "action": "delayed",
                "status_code": "4.2.0",
                "diagnostic": "smtp; 450 mailbox busy",
                "original_message_id": "<original-1@luokechem.com>",
            }],
        }, now="2026-09-25 16:30:00")
        conn.commit()
        conn.close()

        summary = EBSYNC.finalize_ready_once(dry_run=False, limit=10)
        self.assertTrue(summary["schema_ready"])
        self.assertEqual(summary["processed"], 1)
        self.assertEqual(summary["counts"], {"temporary": 1})

        conn = db.get_conn()
        row = conn.execute(
            """SELECT state,final_classification,final_rule_version
               FROM email_bounce_unparsed WHERE id=?""",
            (rid,),
        ).fetchone()
        self.assertEqual(row["state"], "classified_temporary")
        self.assertEqual(row["final_classification"], "temporary")
        self.assertEqual(
            row["final_rule_version"], "unparsed-bounce-final-v1"
        )
        conn.close()

    def test_finalization_schema_pending_is_read_only_and_safe(self):
        conn = db.get_conn()
        conn.execute("DROP TABLE email_bounce_unparsed")
        conn.execute(
            """CREATE TABLE email_bounce_unparsed(
                 id TEXT PRIMARY KEY,
                 state TEXT,
                 updated_at TEXT
               )"""
        )
        conn.execute(
            """INSERT INTO email_bounce_unparsed(id,state,updated_at)
               VALUES('UBR-OLD','resolved_parsed','2026-09-25 16:30:00')"""
        )
        conn.commit()

        result = EBS.finalize_ready_unparsed(conn, dry_run=False, limit=10)
        self.assertFalse(result["schema_ready"])
        self.assertEqual(result["status"], "schema_pending")
        self.assertEqual(result["processed"], 0)
        row = conn.execute(
            "SELECT id,state FROM email_bounce_unparsed WHERE id='UBR-OLD'"
        ).fetchone()
        self.assertEqual(row["state"], "resolved_parsed")
        conn.close()



if __name__ == "__main__":
    unittest.main()
