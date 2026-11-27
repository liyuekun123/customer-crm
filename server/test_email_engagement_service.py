"""Isolated synthetic email-engagement regression suite; no real CRM access."""
import datetime as dt
import os
import re
import sqlite3
import unittest
from unittest.mock import patch

os.environ["CRM_TEST_MODE"] = "1"
os.environ["CRM_EMAIL_ENGAGEMENT_MODE"] = "test"

import email_engagement_service as ENG
import email_reply_builder as REPLY
import email_outbox_service as OUTBOX
from multi_sales_draft_create_m688 import _manual_body_html
from multi_sales_native_asgi_m640 import _admin_personal_route


class EngagementTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript("""
            CREATE TABLE customers(id TEXT PRIMARY KEY);
            CREATE TABLE contacts(id TEXT PRIMARY KEY, customer_id TEXT,email TEXT,
                                  is_do_not_send INTEGER DEFAULT 0);
            CREATE TABLE email_outbox(
              id TEXT PRIMARY KEY,customer_id TEXT,contact_id TEXT,
              sales_owner_user_id TEXT,cc TEXT,to_addr TEXT,
              status TEXT,approval_status TEXT,review_held_at TEXT,
              body_html TEXT,body_text TEXT,subject TEXT,
              content_hash TEXT,approved_content_hash TEXT,
              updated_at TEXT,sent_at TEXT,smtp_message_id TEXT
            );
            CREATE TABLE change_log(
              entity TEXT,entity_id TEXT,field TEXT,old_value TEXT,
              new_value TEXT,actor TEXT,reason TEXT,worker_run_id TEXT,
              evidence_json TEXT,changed_at TEXT
            );
            INSERT INTO customers VALUES('CUS-TEST');
            INSERT INTO contacts VALUES('CON-TEST','CUS-TEST','buyer@example.test',0);
            INSERT INTO email_outbox VALUES
              ('EML-TEST','CUS-TEST','CON-TEST','usr_alex',NULL,
               'buyer@example.test','awaiting_approval','awaiting_approval',
               NULL,NULL,'We supply HALS-944.','Example subject',NULL,
               NULL,NULL,NULL,NULL);
        """)
        ENG.migrate_empty_schema(self.conn)
        self.conn.execute("ALTER TABLE email_outbox ADD COLUMN reply_to_inbound_id TEXT")
        self.conn.execute("ALTER TABLE email_outbox ADD COLUMN in_reply_to TEXT")
        self.conn.execute("ALTER TABLE email_outbox ADD COLUMN email_mcp_msgid TEXT")
        self.conn.execute("CREATE TABLE email_inbound(id TEXT PRIMARY KEY,customer_id TEXT,body_html TEXT)")

    def tearDown(self):
        self.conn.close()

    def _prepare(self):
        return ENG.prepare(self.conn, "EML-TEST", "usr_alex",
                           base_url="https://tracking.example.test")

    def _sent(self):
        self.conn.execute(
            "UPDATE email_outbox SET status='sent',sent_at=?,smtp_message_id=? "
            "WHERE id='EML-TEST'",
            (ENG.utc_now(),"<synthetic-accepted@test.invalid>"))
        self.conn.commit()

    def _grant(self):
        self.conn.execute(
            """INSERT INTO email_engagement_permissions
              (contact_id,customer_id,allowed,legal_basis,policy_version,evidence_ref,
               recorded_by,recorded_at_utc)
               VALUES('CON-TEST','CUS-TEST',1,'documented-consent','opt-in-v1',
                      'synthetic-test','usr_alex',?)""", (ENG.utc_now(),))

    def test_quoted_original_open_pixel_is_removed_before_new_tracking(self):
        old_pixel = ('<img src="https://tracking.example.test/o/'
                     + 'A'*48 + '" width="1" height="1" alt="" style="display:none" />')
        inbound_html = '<html><body><div>Prior answer</div>' + old_pixel + '</body></html>'
        reply_html = '<html><body><p>New reply</p><blockquote>' + inbound_html + '</blockquote></body></html>'
        self.conn.execute("INSERT INTO email_inbound VALUES('INB-TEST','CUS-TEST',?)",
                          (inbound_html,))
        self.conn.execute("""UPDATE email_outbox SET body_html=?,reply_to_inbound_id='INB-TEST'
                            WHERE id='EML-TEST'""", (reply_html,))
        result = self._prepare()
        rendered = self.conn.execute(
            "SELECT body_html FROM email_outbox WHERE id='EML-TEST'").fetchone()[0]
        self.assertEqual(result['inherited_quote_pixels_removed'], 1)
        self.assertNotIn('A'*48, rendered)
        self.assertIn('Prior answer', rendered)
        self.assertEqual(len(re.findall(r'/o/[A-Za-z0-9_-]{40,}', rendered)), 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_engagement_manifests").fetchone()[0], 1)

    def test_quoted_sent_parent_pixel_is_removed_but_quote_and_thread_remain(self):
        token = "P"*48
        pixel = '<img src="https://tracking.example.test/o/'+token+'" width="1" height="1">'
        parent_html = '<p>Previously supplied technical data.</p>'+pixel
        self.conn.execute(
            """INSERT INTO email_outbox
               (id,customer_id,contact_id,sales_owner_user_id,to_addr,
                status,approval_status,body_html,body_text,subject,
                smtp_message_id,sent_at)
               VALUES('EML-PARENT','CUS-TEST','CON-TEST','usr_alex',
               'buyer@example.test','sent','approved',?,?,'Original',
               '<original-thread@example.test>',?)""",
            (parent_html,"Previously supplied technical data.",ENG.utc_now()))
        self.conn.execute(
            """INSERT INTO email_engagement_manifests
               (email_id,customer_id,contact_id,sender_user_id,rendered_hash,
                policy_version,created_at_utc)
               VALUES('EML-PARENT','CUS-TEST','CON-TEST','usr_alex',
               'parent-hash','opt-in-v1',?)""",(ENG.utc_now(),))
        self.conn.execute(
            """INSERT INTO email_engagement_tokens
               (token_hash,email_id,kind,link_id,expires_at_utc)
               VALUES(?,'EML-PARENT','open',NULL,?)""",
            (ENG._token_hash(token),ENG.utc_now()))
        quote = '<p>Following up</p><blockquote>'+parent_html+'</blockquote>'
        self.conn.execute(
            """UPDATE email_outbox SET body_html=?,
               in_reply_to='<original-thread@example.test>'
               WHERE id='EML-TEST'""", (quote,))
        result = self._prepare()
        row = self.conn.execute(
            "SELECT body_html,in_reply_to FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone()
        self.assertEqual(result["outbound_quote_pixels_removed"],1)
        self.assertNotIn(token,row["body_html"])
        self.assertIn("Previously supplied technical data.",row["body_html"])
        self.assertEqual(row["in_reply_to"],"<original-thread@example.test>")
        self.assertEqual(len(re.findall(
            r'/o/[A-Za-z0-9_-]{40,}',row["body_html"])),1)

    def test_new_followup_quote_never_copies_old_tracking_pixel(self):
        token = "Q"*48
        source = {
            "body_html": ('<p>Original technical offer</p><img src="'
                          'https://track.lanjingchemical.com/o/'+token+
                          '" width="1" height="1" alt="" style="display:none">'),
            "body_text": "Original technical offer",
            "subject": "Original technical offer",
            "from_addr": "alex@lanjingchemical.com",
        }
        html = REPLY.build_reply_html("Just following up.",source)
        self.assertIn("Original technical offer",html)
        self.assertNotIn(token,html)
        self.assertIn("gmail_quote",html)

    def test_cancelled_review_successor_pixel_is_removed_by_ownership(self):
        token = "R"*48
        source_html = ('<p>Draft source content</p><img src="'
                       'https://tracking.example.test/o/'+token+'">')
        self.conn.execute(
            """INSERT INTO email_outbox
               (id,customer_id,contact_id,sales_owner_user_id,to_addr,
                status,approval_status,body_html,subject)
               VALUES('EML-CANCELLED','CUS-TEST','CON-TEST','usr_alex',
               'buyer@example.test','cancelled','revoked',?,'Original')""",
            (source_html,))
        self.conn.execute(
            """INSERT INTO email_engagement_manifests
               (email_id,customer_id,contact_id,sender_user_id,rendered_hash,
                policy_version,created_at_utc)
               VALUES('EML-CANCELLED','CUS-TEST','CON-TEST','usr_alex',
               'source-hash','opt-in-v1',?)""",(ENG.utc_now(),))
        self.conn.execute(
            """INSERT INTO email_engagement_tokens
               (token_hash,email_id,kind,link_id,expires_at_utc)
               VALUES(?,'EML-CANCELLED','open',NULL,?)""",
            (ENG._token_hash(token),ENG.utc_now()))
        successor = '<div>Rewritten note</div><blockquote>'+source_html+'</blockquote>'
        cleaned,count=ENG.clean_verified_cancelled_clone_pixels(
            self.conn,'EML-CANCELLED','CUS-TEST',successor)
        self.assertEqual(count,1)
        self.assertNotIn(token,cleaned)
        self.assertIn("Rewritten note",cleaned)
        self.assertIn("Draft source content",cleaned)
        # An unrelated token and a different customer must never be stripped.
        unknown=successor.replace(token,'S'*48)
        self.assertEqual(ENG.clean_verified_cancelled_clone_pixels(
            self.conn,'EML-CANCELLED','CUS-TEST',unknown),(unknown,0))
        self.assertEqual(ENG.clean_verified_cancelled_clone_pixels(
            self.conn,'EML-CANCELLED','CUS-OTHER',successor),(successor,0))

    def test_unverified_sent_parent_pixel_fails_closed(self):
        token = "U"*48
        quote = '<blockquote><img src="https://tracking.example.test/o/'+token+'"></blockquote>'
        self.conn.execute(
            """INSERT INTO email_outbox
               (id,customer_id,contact_id,sales_owner_user_id,to_addr,
                status,approval_status,body_html,subject,smtp_message_id,sent_at)
               VALUES('EML-PARENT','CUS-TEST','CON-TEST','usr_alex',
               'buyer@example.test','sent','approved',?,'Original',
               '<original-thread@example.test>',?)""",(quote,ENG.utc_now()))
        self.conn.execute(
            """UPDATE email_outbox SET body_html=?,in_reply_to=?
               WHERE id='EML-TEST'""",(quote,'<original-thread@example.test>'))
        with self.assertRaisesRegex(ENG.EngagementError,'Tracking pixel already present'):
            self._prepare()

    def test_unproven_quote_pixel_is_not_silently_removed(self):
        known = '<img src="https://tracking.example.test/o/' + 'B'*48 + '">'
        unknown = '<img src="https://tracking.example.test/o/' + 'C'*48 + '">'
        self.conn.execute("INSERT INTO email_inbound VALUES('INB-TEST','CUS-TEST',?)",
                          (known,))
        self.conn.execute("""UPDATE email_outbox SET body_html=?,reply_to_inbound_id='INB-TEST'
                            WHERE id='EML-TEST'""", ('<blockquote>'+unknown+'</blockquote>',))
        with self.assertRaisesRegex(ENG.EngagementError, 'Tracking pixel already present'):
            self._prepare()
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_engagement_manifests").fetchone()[0], 0)

    def test_other_customer_inbound_cannot_authorize_quote_pixel_cleanup(self):
        original = '<img src="https://tracking.example.test/o/' + 'D'*48 + '">'
        self.conn.execute("INSERT INTO email_inbound VALUES('INB-TEST','CUS-OTHER',?)",
                          (original,))
        self.conn.execute("""UPDATE email_outbox SET body_html=?,reply_to_inbound_id='INB-TEST'
                            WHERE id='EML-TEST'""", ('<blockquote>'+original+'</blockquote>',))
        with self.assertRaisesRegex(ENG.EngagementError, 'Tracking pixel already present'):
            self._prepare()

    def test_default_off_even_if_schema_exists(self):
        with patch.dict(os.environ, {"CRM_EMAIL_ENGAGEMENT_MODE": "off"}):
            with self.assertRaisesRegex(ENG.EngagementError, "disabled"):
                self._prepare()

    def test_explicit_global_on_runs_live_without_owner_test_restriction(self):
        # No external email is sent; edge publication is mocked.
        env = {"CRM_EMAIL_ENGAGEMENT_MODE": "owner_test",
               "CRM_EMAIL_ENGAGEMENT_EDGE_READY": "1",
               "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED": "0"}
        with patch.dict(os.environ, env):
            self.assertEqual(ENG.effective_mode(self.conn), "owner_test")
            self.conn.execute("INSERT INTO email_engagement_global_switch VALUES"
                              "(1,1,'usr_alex',?)", (ENG.utc_now(),))
            self.assertEqual(ENG.effective_mode(self.conn), "live")
            self.assertTrue(ENG.active_for_tests_or_consent(self.conn))
            with patch.object(ENG.EDGE, "publish") as publish:
                self.assertTrue(self._prepare()["tracking_enabled"])
                self.assertEqual(len(publish.call_args.args[0]), 1)
            self.assertIsNone(self.conn.execute(
                "SELECT approved_content_hash FROM email_outbox"
            ).fetchone()[0])
            self.conn.execute("UPDATE email_engagement_global_switch SET enabled=0")
            self.assertEqual(ENG.effective_mode(self.conn), "off")
            self.assertFalse(ENG.active_for_tests_or_consent(self.conn))

    def test_explicit_live_customer_off_blocks_preparation(self):
        self.conn.execute("INSERT INTO email_engagement_global_switch VALUES"
                          "(1,1,'usr_alex',?)", (ENG.utc_now(),))
        self.conn.execute("INSERT INTO email_engagement_customer_switches VALUES"
                          "('CUS-TEST',0,'usr_alex',?)", (ENG.utc_now(),))
        with patch.dict(os.environ, {"CRM_EMAIL_ENGAGEMENT_MODE": "owner_test",
                                    "CRM_EMAIL_ENGAGEMENT_EDGE_READY": "1"}):
            self.assertEqual(ENG.effective_mode(self.conn), "live")
            with self.assertRaisesRegex(ENG.EngagementError, "customer switch"):
                self._prepare()
            self.assertEqual(self.conn.execute(
                "SELECT count(*) FROM email_engagement_manifests"
            ).fetchone()[0], 0)

    def test_global_and_customer_switch_precedence_blocks_prepare(self):
        self.assertTrue(ENG.tracking_switches(self.conn, "CUS-TEST")["effective_enabled"])
        self.conn.execute(
            "INSERT INTO email_engagement_customer_switches VALUES"
            "('CUS-TEST',0,'usr_alex',?)", (ENG.utc_now(),))
        view=ENG.tracking_switches(self.conn, "CUS-TEST")
        self.assertTrue(view["global_enabled"])
        self.assertFalse(view["customer_enabled"])
        self.assertFalse(view["effective_enabled"])
        with self.assertRaisesRegex(ENG.EngagementError, "customer switch"):
            self._prepare()
        self.conn.execute(
            "UPDATE email_engagement_customer_switches SET enabled=1")
        self.conn.execute(
            "INSERT INTO email_engagement_global_switch VALUES"
            "(1,0,'usr_alex',?)", (ENG.utc_now(),))
        self.assertFalse(ENG.tracking_switches(
            self.conn, "CUS-TEST")["effective_enabled"])
        with self.assertRaisesRegex(ENG.EngagementError, "global or customer"):
            self._prepare()
        self.conn.execute("UPDATE email_engagement_global_switch SET enabled=1")
        self.assertTrue(ENG.tracking_switches(
            self.conn, "CUS-TEST")["effective_enabled"])
        self.assertTrue(self._prepare()["approval_required"])

    def test_prepare_changes_approved_preview_and_requires_new_approval(self):
        result = self._prepare()
        row = self.conn.execute("SELECT * FROM email_outbox").fetchone()
        self.assertTrue(result["approval_required"])
        self.assertEqual(row["content_hash"], OUTBOX.compute_content_hash(dict(row)))
        self.assertIsNone(row["approved_content_hash"])
        self.assertIn("/o/", row["body_html"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_engagement_tokens").fetchone()[0], 1)
        ENG.require_consistent(self.conn, dict(row))
        with self.assertRaisesRegex(ENG.EngagementError, "Already prepared"):
            self._prepare()

    def test_missing_pixel_reprepares_same_unsent_draft_and_revokes_old_tokens(self):
        original = self._prepare()
        self.assertTrue(original["tracking_enabled"])
        old_hash = self.conn.execute(
            "SELECT token_hash FROM email_engagement_tokens"
        ).fetchone()[0]
        source = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertTrue(ENG.tracking_artifacts_valid(self.conn, source))
        # Simulate a signature repair that accidentally rebuilt the HTML
        # without its pixel. This is a synthetic draft, not a real customer.
        source["body_html"] = "<html><body><p>Repaired footer</p></body></html>"
        new_hash = OUTBOX.compute_content_hash(source)
        self.conn.execute(
            "UPDATE email_outbox SET body_html=?,content_hash=? WHERE id='EML-TEST'",
            (source["body_html"], new_hash),
        )
        with self.assertRaisesRegex(ENG.EngagementError, "changed"):
            ENG.require_consistent(self.conn, {**source, "content_hash": new_hash})
        prepared = self._prepare()
        self.assertTrue(prepared["reprepared"])
        repaired = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        self.assertTrue(ENG.tracking_artifacts_valid(self.conn, repaired))
        ENG.require_consistent(self.conn, repaired)
        self.assertEqual(repaired["status"], "awaiting_approval")
        self.assertIsNone(repaired["approved_content_hash"])
        self.assertIsNone(repaired["sent_at"])
        self.assertNotEqual(repaired["content_hash"], new_hash)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_engagement_tokens WHERE revoked_at_utc IS NULL"
        ).fetchone()[0], 1)
        self.assertIsNotNone(self.conn.execute(
            "SELECT revoked_at_utc FROM email_engagement_tokens WHERE token_hash=?",
            (old_hash,),
        ).fetchone()[0])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM change_log WHERE field='rendered_hash'"
        ).fetchone()[0], 1)

    def test_owned_pixel_survives_editor_change_without_reissuing_tokens(self):
        self._prepare()
        source = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        source["body_html"] += "<p>Owner's edited text</p>"
        digest = OUTBOX.compute_content_hash(source)
        self.conn.execute(
            "UPDATE email_outbox SET body_html=?,content_hash=? WHERE id='EML-TEST'",
            (source["body_html"],digest),
        )
        prepared = self._prepare()
        self.assertTrue(prepared["reprepared"])
        self.assertEqual(prepared["hash"], digest)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_engagement_tokens"
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT rendered_hash FROM email_engagement_manifests"
        ).fetchone()[0],digest)

    def test_unknown_or_partial_pixel_refuses_reprepare(self):
        self._prepare()
        source = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-TEST'"
        ).fetchone())
        source["body_html"] += '<img src="https://tracking.example.test/o/' + 'A'*44 + '">'
        digest = OUTBOX.compute_content_hash(source)
        self.conn.execute(
            "UPDATE email_outbox SET body_html=?,content_hash=? WHERE id='EML-TEST'",
            (source["body_html"],digest),
        )
        with self.assertRaisesRegex(ENG.EngagementError, "Unverified tracking"):
            self._prepare()
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_engagement_tokens WHERE revoked_at_utc IS NOT NULL"
        ).fetchone()[0],0)

    def test_orphan_replacement_reassigns_old_pixel_to_fresh_identity(self):
        self.conn.execute('ALTER TABLE email_outbox ADD COLUMN ai_metadata_json TEXT')
        base='<html><body><p>Unchanged buyer reply</p></body></html>'
        tracked,tokens,_=ENG.render_approved_preview(
            base,'','https://tracking.example.test')
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,sales_owner_user_id,to_addr,
            status,approval_status,body_html,body_text,subject)
            VALUES('EML-FAILED','CUS-TEST','CON-TEST','usr_alex',
                   'buyer@example.test','failed','approved',?,?,?)""",
            (tracked,'Unchanged buyer reply','Example subject'))
        source=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FAILED'").fetchone())
        self.conn.execute("""INSERT INTO email_engagement_manifests(
             email_id,customer_id,contact_id,sender_user_id,rendered_hash,
             policy_version,created_at_utc) VALUES(?,?,?,?,?,?,?)""",
             ('EML-FAILED','CUS-TEST','CON-TEST','usr_alex',
              OUTBOX.compute_content_hash(source),'opt-in-v1',ENG.utc_now()))
        self.conn.execute("""INSERT INTO email_engagement_tokens(
             token_hash,email_id,kind,link_id,expires_at_utc)
             VALUES(?, 'EML-FAILED', 'open', NULL, ?)""",
             (tokens[0]['hash'],ENG.utc_now()))
        self.conn.execute("""UPDATE email_outbox SET body_html=?,
             ai_metadata_json=? WHERE id='EML-TEST'""",
             (tracked,'{"replacement_of":"EML-FAILED"}'))
        self.assertTrue(self._prepare()['tracking_enabled'])
        result=self.conn.execute("SELECT body_html FROM email_outbox WHERE id='EML-TEST'").fetchone()[0]
        self.assertEqual(result.count('/o/'),1)
        self.assertNotEqual(result,tracked)
        new_raw=re.search(r'/o/([A-Za-z0-9_-]+)',result).group(1)
        self.assertNotEqual(ENG._token_hash(new_raw),tokens[0]['hash'])
        old_html=self.conn.execute("SELECT body_html FROM email_outbox WHERE id='EML-FAILED'").fetchone()[0]
        self.assertEqual(old_html,tracked)

    def test_orphan_replacement_refuses_unproven_tracking(self):
        self.conn.execute('ALTER TABLE email_outbox ADD COLUMN ai_metadata_json TEXT')
        forged='<img src="https://tracking.example.test/o/'+'X'*48+'" width="1" height="1" alt="" style="display:none">'
        self.conn.execute("""UPDATE email_outbox SET body_html=?,
             ai_metadata_json=? WHERE id='EML-TEST'""",
             (forged,'{"replacement_of":"EML-NOT-REAL"}'))
        with self.assertRaises(ENG.EngagementError):
            self._prepare()
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_engagement_manifests").fetchone()[0],0)

    def test_links_are_rewritten_only_for_allowlisted_targets(self):
        markup, tokens, links = ENG.render_approved_preview(
            '<a href="https://lanjingchemical.com/products/hals-944/">TDS</a>'
            '<a href="https://elsewhere.example/test">Other</a>'
            '<a href="mailto:buyer@example.test">Mail</a>',
            "", "https://tracking.example.test")
        self.assertEqual(len(links), 1)
        self.assertEqual(len(tokens), 2)
        self.assertIn("https://tracking.example.test/c/", markup)
        self.assertIn('href="https://elsewhere.example/test"', markup)
        self.assertEqual(links[0]["product_category"], "HALS")
        self.assertEqual(links[0]["grade_hint"], "944")
        self.assertFalse(ENG._target_allowed("https://lanjingchemical.com.evil.test/"))
        self.assertFalse(ENG._target_allowed("http://lanjingchemical.com/"))
        self.assertFalse(ENG._target_allowed("https://lanjingchemical.com/privacy/"))
        self.assertFalse(ENG._target_allowed("https://lanjingchemical.com/products/a/?token=private"))
        self.assertFalse(ENG._target_allowed("https://lanjingchemical.com:bad/products/a/"))

    def test_manual_editor_safe_catalogue_link_is_click_trackable(self):
        source=_manual_body_html(
            "The catalogue is here:\nhttps://lanjingchemical.com/catalogue/\n"
            "<script>alert(1)</script>\nhttps://lanjingchemical.com/login/")
        self.assertIn(
            '<a href="https://lanjingchemical.com/catalogue/">',source)
        self.assertNotIn('<script>',source)
        self.assertNotIn('<a href="https://lanjingchemical.com/login/">',source)
        rendered,tokens,links=ENG.render_approved_preview(
            source,"","https://tracking.example.test")
        self.assertIn("https://tracking.example.test/c/",rendered)
        self.assertEqual(len(links),1)
        self.assertEqual(len(tokens),2)

    def test_only_owner_self_test_new_draft_uses_scoped_creator(self):
        actor={"id":"usr_alex","username":"alexli","role":"admin",
               "status":"active"}
        env={"CRM_EMAIL_ENGAGEMENT_MODE":"owner_test",
             "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED":"1",
             "LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED":"1"}
        with patch.dict(os.environ,env):
            self.assertEqual(_admin_personal_route(
                "ignored",actor,{"method":"POST",
                "path":"/api/customers/CUS-0281/email-outbox"}),"scoped")
            self.assertEqual(_admin_personal_route(
                "ignored",actor,{"method":"POST",
                "path":"/api/customers/CUS-0282/email-outbox"}),"legacy")
        env["CRM_EMAIL_ENGAGEMENT_MODE"]="off"
        with patch.dict(os.environ,env):
            self.assertEqual(_admin_personal_route(
                "ignored",actor,{"method":"POST",
                "path":"/api/customers/CUS-0281/email-outbox"}),"legacy")

    def test_cc_is_tracked_at_email_level_without_person_attribution(self):
        self.conn.execute("UPDATE email_outbox SET cc='iris@lanjingchemical.com'")
        result = self._prepare()
        self.assertTrue(result["tracking_enabled"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_engagement_manifests"
        ).fetchone()[0], 1)
        self.assertIn("/o/", self.conn.execute(
            "SELECT body_html FROM email_outbox"
        ).fetchone()[0])

    def test_bcc_does_not_disable_email_level_tracking(self):
        self.conn.execute("ALTER TABLE email_outbox ADD COLUMN bcc TEXT")
        self.conn.execute("UPDATE email_outbox SET bcc='archive@example.test'")
        self.assertTrue(self._prepare()["tracking_enabled"])

    def test_primary_recipient_contact_mismatch_still_fails_closed(self):
        self.conn.execute("UPDATE email_outbox SET cc=NULL,to_addr='other@example.test'")
        with self.assertRaisesRegex(ENG.EngagementError, "does not match"):
            self._prepare()

    def test_owner_and_approval_are_not_bypassed(self):
        with self.assertRaisesRegex(ENG.EngagementError, "not owned"):
            ENG.prepare(self.conn,"EML-TEST","usr_iris",
                        base_url="https://tracking.example.test")
        self.conn.execute("UPDATE email_outbox SET approval_status='approved'")
        with self.assertRaisesRegex(ENG.EngagementError, "unapproved"):
            self._prepare()

    def test_observations_never_create_buyer_facts(self):
        self._prepare()
        body = self.conn.execute("SELECT body_html FROM email_outbox").fetchone()[0]
        token = re.search(r"/o/([A-Za-z0-9_-]+)", body).group(1)
        now = ENG.utc_now()
        with self.assertRaisesRegex(ENG.EngagementError, "No accepted sent"):
            ENG.observe(self.conn,event_id="evt-before-send",token=token,
                        kind="open",observed_at_utc=now)
        self._sent()
        first = ENG.observe(self.conn,event_id="evt-test-open",token=token,
                            kind="open",observed_at_utc=now,bot_suspected=True)
        duplicate = ENG.observe(self.conn,event_id="evt-test-open",token=token,
                                kind="open",observed_at_utc=now)
        self.assertFalse(first["duplicate"])
        self.assertTrue(duplicate["duplicate"])
        signals = ENG.customer_signals(self.conn,"CUS-TEST",actor="usr_alex")
        self.assertEqual(len(signals), 1)
        self.assertEqual(ENG.customer_signals(self.conn,"CUS-TEST",actor="usr_iris"),[])
        context = ENG.ai_context(self.conn,"CUS-TEST",actor="usr_alex")
        self.assertFalse(context["is_buyer_statement"])
        self.assertFalse(context["buyer_product_interest_confirmed"])

    def test_revocation_blocks_ingestion_without_unsending(self):
        self._prepare()
        body = self.conn.execute("SELECT body_html FROM email_outbox").fetchone()[0]
        token = re.search(r"/o/([A-Za-z0-9_-]+)", body).group(1)
        self._sent()
        ENG.revoke(self.conn,"EML-TEST")
        with self.assertRaisesRegex(ENG.EngagementError, "revoked"):
            ENG.observe(self.conn,event_id="evt-revoked",token=token,kind="open",
                        observed_at_utc=ENG.utc_now())
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox").fetchone()[0], "sent")

    def test_existing_tracking_event_is_blocked_by_both_switch_levels(self):
        self._prepare()
        markup = self.conn.execute("SELECT body_html FROM email_outbox").fetchone()[0]
        token = re.search(r"/o/([A-Za-z0-9_-]+)", markup).group(1)
        self._sent()
        self.conn.execute(
            "INSERT INTO email_engagement_customer_switches VALUES"
            "('CUS-TEST',0,'usr_alex',?)", (ENG.utc_now(),))
        with self.assertRaisesRegex(ENG.EngagementError, "customer switch"):
            ENG.observe(self.conn,event_id="evt-customer-off",token=token,
                        kind="open",observed_at_utc=ENG.utc_now())
        self.conn.execute("UPDATE email_engagement_customer_switches SET enabled=1")
        self.conn.execute(
            "INSERT INTO email_engagement_global_switch VALUES"
            "(1,0,'usr_alex',?)", (ENG.utc_now(),))
        with self.assertRaisesRegex(ENG.EngagementError, "global or customer"):
            ENG.observe(self.conn,event_id="evt-global-off",token=token,
                        kind="open",observed_at_utc=ENG.utc_now())
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_engagement_observations").fetchone()[0], 0)

    def test_cloudflare_hash_replay_after_mac_offline_is_idempotent(self):
        self._prepare()
        markup = self.conn.execute("SELECT body_html FROM email_outbox").fetchone()[0]
        raw_token = re.search(r"/o/([A-Za-z0-9_-]+)", markup).group(1)
        self._sent()
        # Simulate an event collected while Mac was offline 12 days ago.
        past = dt.datetime.now(dt.timezone.utc)-dt.timedelta(days=12)
        self.conn.execute("UPDATE email_outbox SET sent_at=? WHERE id='EML-TEST'",
                          ((past-dt.timedelta(minutes=2)).isoformat(),))
        event = {"event_id":"cloudflare-replay-0001","token_hash":ENG._token_hash(raw_token),
                 "kind":"open","observed_at_utc":past.isoformat()}
        self.assertFalse(ENG.observe(self.conn,**event)["duplicate"])
        self.assertTrue(ENG.observe(self.conn,**event)["duplicate"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_engagement_observations").fetchone()[0],1)
        with self.assertRaisesRegex(ENG.EngagementError,"outside allowed time window"):
            ENG.observe(self.conn,event_id="legacy-replay-0001",token=raw_token,
                        kind="open",observed_at_utc=past.isoformat())

    def test_untrusted_token_hash_and_wrong_token_pair_rejected(self):
        self._prepare()
        self._sent()
        with self.assertRaisesRegex(ENG.EngagementError,"Invalid event token"):
            ENG.observe(self.conn,event_id="bad-both-0001",token="X"*43,
                        token_hash="a"*64,kind="open",observed_at_utc=ENG.utc_now())
        with self.assertRaisesRegex(ENG.EngagementError,"Invalid event token hash"):
            ENG.observe(self.conn,event_id="bad-hash-0001",token_hash="Z"*64,
                        kind="open",observed_at_utc=ENG.utc_now())
        with self.assertRaisesRegex(ENG.EngagementError,"Unknown or revoked"):
            ENG.observe(self.conn,event_id="unknown-hash-0001",token_hash="a"*64,
                        kind="open",observed_at_utc=ENG.utc_now())

    def test_manifest_detects_subsequent_html_edit(self):
        self._prepare()
        row = dict(self.conn.execute("SELECT * FROM email_outbox").fetchone())
        row["body_html"] += "<p>edited</p>"
        with self.assertRaisesRegex(ENG.EngagementError, "changed"):
            ENG.require_consistent(self.conn,row)

    def test_click_is_weak_interest_not_proven_purchase(self):
        self.conn.execute(
            "UPDATE email_outbox SET body_html=? WHERE id='EML-TEST'",
            ('<html><body><a href="https://lanjingchemical.com/products/hals-944/">'
             'HALS-944</a></body></html>',))
        self._prepare()
        source = self.conn.execute("SELECT body_html FROM email_outbox").fetchone()[0]
        token = re.search(r"/c/([A-Za-z0-9_-]+)", source).group(1)
        self._sent()
        ENG.observe(self.conn,event_id="evt-click-001",token=token,kind="click",
                    observed_at_utc=ENG.utc_now())
        result=ENG.ai_context(self.conn,"CUS-TEST",actor="usr_alex")
        self.assertEqual(result["link_interest"][0]["category"],"HALS")
        self.assertEqual(result["link_interest"][0]["grade"],"944")
        self.assertFalse(result["buyer_product_interest_confirmed"])
        self.assertFalse(result["is_buyer_statement"])

    def test_edge_publication_failure_does_not_change_draft(self):
        self._grant()
        with patch.dict(os.environ,{
                "CRM_EMAIL_ENGAGEMENT_MODE":"live",
                "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"1",
                "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1"}):
            with patch.object(ENG.EDGE,"publish",
                              side_effect=ENG.EDGE.EdgePublishError("edge down")):
                with self.assertRaisesRegex(ENG.EngagementError,"edge down"):
                    self._prepare()
        row = self.conn.execute("SELECT * FROM email_outbox").fetchone()
        self.assertIsNone(row["body_html"])
        self.assertIsNone(row["content_hash"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_engagement_manifests").fetchone()[0],0)

    def test_live_edge_publishes_before_approval_without_user_identifiers(self):
        self._grant()
        with patch.dict(os.environ,{
                "CRM_EMAIL_ENGAGEMENT_MODE":"live",
                "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"1",
                "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1"}):
            with patch.object(ENG.EDGE,"publish") as publishing:
                self._prepare()
                routes=publishing.call_args.args[0]
                self.assertEqual(len(routes),1)
                self.assertEqual(routes[0]["kind"],"open")
                self.assertNotIn("customer_id",routes[0])
                self.assertNotIn("email",routes[0])

    def test_live_requires_recorded_contact_permission(self):
        with patch.dict(os.environ,{
                "CRM_EMAIL_ENGAGEMENT_MODE":"live",
                "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"1",
                "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1"}):
            with self.assertRaisesRegex(ENG.EngagementError,"permission"):
                self._prepare()

    def test_owner_test_only_self_mailbox_with_real_publish_and_sent_proof(self):
        self.conn.execute("INSERT INTO customers VALUES('CUS-0281')")
        self.conn.execute(
            "INSERT INTO contacts VALUES('CON-0405','CUS-0281',"
            "'liyuekunqd@gmail.com',0)")
        self.conn.execute(
            """INSERT INTO email_outbox
              (id,customer_id,contact_id,sales_owner_user_id,to_addr,status,
               approval_status,body_html,subject)
              VALUES(?,?,?,?,?,?,?,?,?)""",
            ('EML-OWNER','CUS-0281','CON-0405','usr_alex',
             'liyuekunqd@gmail.com','awaiting_approval','awaiting_approval',
             '<html><body><a href="https://lanjingchemical.com/products/hals-944/">'
             'Product</a></body></html>','Synthetic self-test'))
        self.conn.execute(
            """INSERT INTO email_engagement_permissions
              (contact_id,customer_id,allowed,legal_basis,policy_version,
               evidence_ref,recorded_by,recorded_at_utc)
              VALUES('CON-0405','CUS-0281',1,'explicit_consent','opt-in-v1',
                     'self-owned-test','usr_alex',?)""", (ENG.utc_now(),))
        scoped = {
            "CRM_EMAIL_ENGAGEMENT_MODE":"owner_test",
            "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1",
            "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"0",
            "CRM_ENGAGEMENT_OWNER_TEST_EMAIL":"liyuekunqd@gmail.com",
            "CRM_ENGAGEMENT_OWNER_TEST_CUSTOMER":"CUS-0281",
            "CRM_ENGAGEMENT_OWNER_TEST_CONTACT":"CON-0405",
            "CRM_ENGAGEMENT_OWNER_TEST_OWNER":"usr_alex",
        }
        with patch.dict(os.environ, scoped):
            self.assertTrue(ENG.active_for_tests_or_consent())
            with self.assertRaisesRegex(ENG.EngagementError,"restricted"):
                self._prepare()
            with patch.object(ENG.EDGE, "publish") as publishing:
                result = ENG.prepare(self.conn, "EML-OWNER", "usr_alex")
            self.assertEqual(result["links"], 1)
            self.assertEqual(len(publishing.call_args.args[0]), 2)
            body = self.conn.execute(
                "SELECT body_html FROM email_outbox WHERE id='EML-OWNER'"
            ).fetchone()[0]
            token = re.search(r"/o/([A-Za-z0-9_-]+)", body).group(1)
            with self.assertRaisesRegex(ENG.EngagementError,"No accepted sent"):
                ENG.observe(self.conn,event_id="evt-owner-before",token=token,
                            kind="open",observed_at_utc=ENG.utc_now())
            self.conn.execute(
                "UPDATE email_outbox SET status='sent',sent_at=?,smtp_message_id=? "
                "WHERE id='EML-OWNER'",
                (ENG.utc_now(),"<synthetic@test.invalid>"))
            actual = ENG.observe(self.conn,event_id="evt-owner-after",
                                 token=token,kind="open",
                                 observed_at_utc=ENG.utc_now())
            self.assertTrue(actual["accepted"])
            self.assertEqual(len(ENG.customer_signals(
                self.conn,"CUS-0281",actor="usr_alex")),1)
        with patch.dict(os.environ, {**scoped,
                "CRM_ENGAGEMENT_OWNER_TEST_CONTACT":"CON-TEST"}):
            self.assertFalse(ENG.active_for_tests_or_consent())

    def test_do_not_send_is_not_eligible_for_tracking(self):
        self.conn.execute("UPDATE contacts SET is_do_not_send=1")
        with self.assertRaisesRegex(ENG.EngagementError,"Do-not-send"):
            self._prepare()


if __name__ == "__main__":
    unittest.main()
