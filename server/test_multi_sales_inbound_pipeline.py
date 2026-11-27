"""M6-04 strict per-mailbox reply/bounce processing with two fake employees."""
from __future__ import annotations
import json
import os
import sqlite3
import unittest
from unittest.mock import patch
import httpx
import db
import multi_sales_mailbox as MAIL
import multi_sales_inbound_pipeline as PIPE
import multi_sales_inbound_review as REVIEW


class AccountInboundPipelineTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.c)
        for suffix in ("b","c"):
            self.c.execute(
                "INSERT INTO crm_users(id,username,display_name,role,status)"
                "VALUES(?,?,?,?,?)",
                ("usr_"+suffix,"user"+suffix,suffix.upper(),"sales","active"))
            self.c.execute(
                "INSERT INTO channel_accounts(id,company_id,channel,address_normalized,"
                "verification_status,enabled) VALUES(?,'LANJING','email',?,'verified',1)",
                ("mail_"+suffix,suffix+"@lanjingchemical.com"))
            self.c.execute("INSERT INTO user_channel_bindings(user_id,account_id,is_default)"
                           "VALUES(?,?,1)",("usr_"+suffix,"mail_"+suffix))
            self.c.execute("INSERT INTO crm_user_preferences(user_id,default_email_account_id)"
                           "VALUES(?,?)",("usr_"+suffix,"mail_"+suffix))
            self.c.execute("INSERT INTO mailbox_transport_profiles(mailbox_account_id,transport_key,status)"
                           "VALUES(?,?,'ready')",("mail_"+suffix,"http://127.0.0.1:"+("4193" if suffix=="b" else "4194")))
            self.c.execute("INSERT INTO customers(id,name,owner_user_id,status)"
                           "VALUES(?,?,?,'待跟进')",("C-"+suffix,suffix+" Test Plastics","usr_"+suffix))
            self.c.execute("INSERT INTO contacts(id,customer_id,name,email) "
                           "VALUES(?,?,?,?)",("CT-"+suffix,"C-"+suffix,"Buyer",suffix+"buyer@example.test"))
            self.c.execute(
                "INSERT INTO email_outbox(id,customer_id,contact_id,status,approval_status,"
                "sales_owner_user_id,mailbox_account_id,transport_job_account_id,"
                "smtp_message_id,to_addr,subject,sent_at) "
                "VALUES(?,?,?,'sent','approved',?,?,?,?,?,?,?)",
                ("E-"+suffix,"C-"+suffix,"CT-"+suffix,"usr_"+suffix,"mail_"+suffix,
                 "mail_"+suffix,"<out-"+suffix+"@lanjing.test>",suffix+"buyer@example.test",
                 "Fake inquiry", "2026-10-28 09:00:00"))
        self.c.commit()

    def tearDown(self):self.c.close()

    def transport(self, records_by_account):
        def handler(request):
            suffix="b" if request.url.port==4193 else "c"
            if request.url.path=="/health":
                return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                                                "mailbox_id":suffix+"@lanjingchemical.com"})
            if request.url.path=="/imap/bootstrap":
                return httpx.Response(200,json={"ok":True,"uidvalidity":"gen-"+suffix,
                                                "after_uid":10})
            if request.url.path in {"/imap/replies","/imap/bounces"}:
                args=json.loads(request.content)
                records=[x for x in records_by_account.get(suffix,[]) if int(x["uid"])>args["after_uid"]]
                return httpx.Response(200,json={"ok":True,"uidvalidity":"gen-"+suffix,
                                                "records":records})
            raise AssertionError("Unexpected "+request.url.path)
        return MAIL.EmailAccountTransport(
            transport=httpx.MockTransport(handler),allowed_ports={4193,4194})

    @staticmethod
    def reply(suffix="b",uid="11", message="reply-1"):
        return {"uid":uid,"kind":"reply","from_addr":suffix+"buyer@example.test",
                "to":[suffix+"@lanjingchemical.com"],"cc":[],
                "in_reply_to":"<out-"+suffix+"@lanjing.test>",
                "message_id":"<"+message+"@example.test>","subject":"Re: Fake inquiry",
                "body_text":"Thanks for the fake example",
                "received_at_bj":"2026-10-29 10:00:00"}

    def process(self,account,stream,records):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1",
                                     "CRM_MULTI_INBOUND_APPLY_ENABLED":"1"}):
            result=PIPE.process_batch(
                self.c,owner_user_id="usr_"+account,account_id="mail_"+account,
                stream=stream,transport=self.transport(records))
            self.c.commit()
            return result

    def test_exact_thread_applied_only_to_correct_account(self):
        record=self.reply()
        result=self.process("b","replies",{"b":[record]})
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["applied"],1,result)
        self.assertEqual(result["quarantined"],0)
        customer=self.c.execute("SELECT status FROM customers WHERE id='C-b'").fetchone()[0]
        self.assertEqual(customer,"已回复")
        self.assertEqual(self.c.execute("SELECT status FROM customers WHERE id='C-c'").fetchone()[0],"待跟进")
        inbound=self.c.execute("SELECT customer_id,mailbox_account_id,event_id FROM email_inbound").fetchone()
        self.assertEqual(tuple(inbound[:2]),("C-b","mail_b"))
        self.assertTrue(inbound[2])
        attr=self.c.execute("SELECT channel_account_id FROM activity_attribution WHERE event_id=?",
                            (inbound[2],)).fetchone()
        self.assertEqual(attr[0],"mail_b")

    def test_other_employee_thread_quarantined_without_customer_effects(self):
        foreign=self.reply("b")
        foreign["to"]=["c@lanjingchemical.com"]
        result=self.process("c","replies",{"c":[foreign]})
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["quarantined"],1)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT status FROM customers WHERE id='C-b'").fetchone()[0],"待跟进")
        self.assertEqual(self.c.execute("SELECT last_uid FROM email_account_sync_cursors "
                                        "WHERE account_id='mail_c'").fetchone()[0],11)
        reason=self.c.execute("SELECT reason FROM email_account_inbound_review").fetchone()[0]
        self.assertEqual(reason,"original_sender_mailbox_mismatch")
        assigned=self.c.execute("SELECT assigned_user_id FROM email_account_inbound_review").fetchone()[0]
        self.assertEqual(assigned,"usr_c")

    def test_new_inquiry_without_thread_goes_to_owner_review(self):
        item=self.reply()
        item.pop("in_reply_to")
        result=self.process("b","replies",{"b":[item]})
        self.assertEqual(result["quarantined"],1)
        assigned=self.c.execute("SELECT assigned_user_id FROM email_account_inbound_review "
                                "WHERE account_id='mail_b'").fetchone()[0]
        self.assertEqual(assigned,"usr_b")
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events WHERE direction='in'").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_account_inbound_review "
                                        "WHERE account_id='mail_b'").fetchone()[0],1)

    def test_duplicate_message_does_not_create_duplicate_events(self):
        first=self.reply()
        second=self.reply(uid="12")
        result=self.process("b","replies",{"b":[first,second]})
        self.assertTrue(result["ok"],result)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],1)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_account_message_receipts").fetchone()[0],2)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events WHERE direction='in'").fetchone()[0],1)

    def test_unknown_sender_is_quarantined_even_with_exact_thread(self):
        item=self.reply()
        item["from_addr"]="stranger@unverified.test"
        result=self.process("b","replies",{"b":[item]})
        self.assertEqual(result["quarantined"],1)
        assigned=self.c.execute("SELECT assigned_user_id FROM email_account_inbound_review "
                                "WHERE account_id='mail_b'").fetchone()[0]
        self.assertEqual(assigned,"usr_b")
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)

    def test_bounce_cross_account_cannot_disable_contact(self):
        item={"uid":"11","kind":"bounce","bounces":[{
            "original_message_id":"<out-b@lanjing.test>",
            "recipient":"bbuyer@example.test","original_recipient_confirmed":True,
            "action":"failed","status_code":"5.1.1","diagnostic":"user unknown"
        }]}
        result=self.process("c","bounces",{"c":[item]})
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["quarantined"],1)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events WHERE direction='in'").fetchone()[0],0)

    def test_verified_permanent_bounce_applies_only_to_original_owner(self):
        item={"uid":"11","kind":"bounce","bounces":[{
            "original_message_id":"<out-b@lanjing.test>",
            "recipient":"bbuyer@example.test",
            "original_recipient_confirmed":True,
            "action":"failed","status_code":"5.1.1",
            "diagnostic":"550 5.1.1 user unknown",
            "bounced_at":"2026-10-29 11:00:00"
        }]}
        result=self.process("b","bounces",{"b":[item]})
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["quarantined"],0,result)
        self.assertEqual(result["applied"],1,result)
        row=self.c.execute("SELECT customer_id,mailbox_account_id,match_status "
                           "FROM email_bounces").fetchone()
        self.assertEqual(tuple(row),("C-b","mail_b","applied"))
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_bounces WHERE customer_id='C-c'"
        ).fetchone()[0],0)

    def test_verified_bounce_parses_original_multiple_recipient_header(self):
        self.c.execute("UPDATE email_outbox SET to_addr=? WHERE id='E-b'",
            ('"Purchasing" <bbuyer@example.test>, "Other" <another@example.test>',))
        self.c.commit()
        result=self.process("b","bounces",{"b":[{"uid":"11","kind":"bounce",
            "bounces":[{"original_message_id":"<out-b@lanjing.test>",
                "recipient":"bbuyer@example.test",
                "original_recipient_confirmed":True,
                "action":"failed","status_code":"5.1.1",
                "diagnostic":"550 5.1.1 user unknown",
                "bounced_at":"2026-10-29 11:00:00"}]}]})
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["applied"],1,result)
        self.assertEqual(result["quarantined"],0,result)

    def test_address_parser_supports_rfc_display_names_and_transport_dicts(self):
        self.assertEqual(PIPE._addresses([
            {"address":"First <one@example.test>"},
            '"Second" <two@example.test>, three@example.test',
        ]),{"one@example.test","two@example.test","three@example.test"})

    def test_imap_error_does_not_advance_cursor_past_unreadable_uid(self):
        item1=self.reply("b",uid="11",message="one")
        item2={"uid":"12","kind":"error","error":"imap read failed"}
        result=self.process("b","replies",{"b":[item1,item2]})
        self.assertFalse(result["ok"],result)
        self.assertEqual(result["last_uid"],11)
        self.assertEqual(self.c.execute(
            "SELECT last_uid FROM email_account_sync_cursors "
            "WHERE account_id='mail_b' AND stream='replies'"
        ).fetchone()[0],11)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_account_message_receipts "
            "WHERE account_id='mail_b'"
        ).fetchone()[0],1)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_account_inbound_review"
        ).fetchone()[0],0)

    def test_personal_mailbox_api_exposes_only_owner_review_and_status(self):
        import tempfile
        import types
        from pathlib import Path
        from unittest.mock import patch
        from fastapi import HTTPException
        import router_email as API
        with tempfile.TemporaryDirectory(prefix="m6_04_ui_") as tmp:
            filename=str(Path(tmp)/"fake.db")
            fileconn=sqlite3.connect(filename)
            self.c.backup(fileconn)
            fileconn.close()
            def conn_factory():
                x=sqlite3.connect(filename)
                x.row_factory=sqlite3.Row
                return x
            account_b=types.SimpleNamespace(state=types.SimpleNamespace(crm_user_id="usr_b"))
            account_c=types.SimpleNamespace(state=types.SimpleNamespace(crm_user_id="usr_c"))
            with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}), \
                 patch.object(API,"get_conn",side_effect=conn_factory):
                rows=API.my_email_accounts(account_b)["accounts"]
                self.assertEqual(len(rows),1)
                self.assertEqual(rows[0]["address_normalized"],"b@lanjingchemical.com")
                self.assertNotIn("credential_ref",rows[0])
                self.assertNotIn("transport_key",rows[0])
                with self.assertRaises(HTTPException) as rejection:
                    API.my_mailbox_inbound_review("mail_c",account_b)
                self.assertEqual(rejection.exception.status_code,403)
                self.assertEqual(API.my_mailbox_inbound_review(
                    "mail_b",account_b)["items"],[])
                with self.assertRaises(HTTPException):
                    API.get_personal_email_signature("mail_b",account_c)

    def test_flag_blocks_unsanctioned_pipeline(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"0",
                                     "CRM_MULTI_INBOUND_APPLY_ENABLED":"0"}):
            with self.assertRaises(PIPE.InboundApplyError):
                PIPE.process_batch(self.c,owner_user_id="usr_b",
                                   account_id="mail_b",stream="replies",
                                   transport=self.transport({"b":[self.reply()]}))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_account_sync_cursors").fetchone()[0],0)


    def test_cross_stream_non_target_messages_are_receipted_not_duplicated_for_review(self):
        bounce={"uid":"11","kind":"bounce","bounces":[{
            "original_message_id":"<out-b@lanjing.test>",
            "recipient":"bbuyer@example.test",
            "original_recipient_confirmed":True,
            "action":"failed","status_code":"5.1.1","diagnostic":"550 user unknown"}]}
        reply=self.reply("b",uid="11",message="cross-stream-reply")
        ignored={"uid":"12","kind":"ignored"}
        reply_result=self.process("b","replies",{"b":[bounce,ignored]})
        bounce_result=self.process("b","bounces",{"b":[reply,ignored]})
        self.assertEqual(reply_result["quarantined"],0,reply_result)
        self.assertEqual(reply_result["ignored"],2,reply_result)
        self.assertEqual(bounce_result["quarantined"],0,bounce_result)
        self.assertEqual(bounce_result["ignored"],2,bounce_result)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_account_inbound_review").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_account_message_receipts").fetchone()[0],4)


    def test_internal_and_known_service_messages_are_ignored_not_quarantined(self):
        internal=self.reply("b",uid="11",message="internal-copy")
        internal["from_addr"]="alex@lanjingchemical.com"
        service=self.reply("b",uid="12",message="meta-security")
        service["from_addr"]="notification@email.meta.com"
        result=self.process("b","replies",{"b":[internal,service]})
        self.assertEqual(result["ignored"],2,result)
        self.assertEqual(result["quarantined"],0,result)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_account_inbound_review").fetchone()[0],0)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_account_message_receipts").fetchone()[0],2)


    def test_review_pagination_counts_actionable_after_audit_filter(self):
        self.c.execute("""INSERT INTO email_account_inbound_review(
             account_id,stream,folder,uidvalidity,uid,reason,evidence_json,
             status,created_at,assigned_user_id)
             VALUES('mail_b','replies','INBOX','gen-b',501,'needs_human',
                    ?,'needs_review','2026-11-03 09:00:00','usr_b')""",
             (json.dumps({"kind":"reply","from_addr":"buyer@example.test"}),))
        for uid in range(600,645):
            self.c.execute("""INSERT INTO email_account_inbound_review(
                 account_id,stream,folder,uidvalidity,uid,reason,evidence_json,
                 status,created_at,assigned_user_id)
                 VALUES('mail_b','replies','INBOX','gen-b',?,'system_notice',
                        ?,'needs_review','2026-11-05 09:00:00','usr_b')""",
                 (uid,json.dumps({"kind":"reply",
                                  "from_addr":"alex@lanjingchemical.com"})))
        self.c.commit()
        items=REVIEW.list_assigned(self.c,"usr_b",limit=1)
        self.assertEqual([x["uid"] for x in items],[501])
        self.assertEqual(REVIEW.actionable_pending_count(self.c,"mail_b"),1)


    def test_review_queue_hides_known_non_target_stream_items_but_keeps_real_review(self):
        records=[
            ("replies",21,"bounce",None),
            ("replies",22,"reply","buyer@example.test"),
            ("replies",25,"reply","alex@lanjingchemical.com"),
            ("replies",26,"reply","notification@email.meta.com"),
            ("bounces",23,"ignored",None),
            ("bounces",24,"bounce",None),
        ]
        for stream,uid,kind,sender in records:
            self.c.execute("""INSERT INTO email_account_inbound_review(
                account_id,stream,folder,uidvalidity,uid,reason,evidence_json,
                status,created_at,assigned_user_id)
                VALUES('mail_b',?,'INBOX','gen-b',?,'synthetic',
                ?,'needs_review','2026-11-03 10:00:00','usr_b')""",
                (stream,uid,json.dumps({"kind":kind,"from_addr":sender,"subject":"synthetic"})))
        self.c.commit()
        items=REVIEW.list_assigned(self.c,"usr_b")
        visible={(x["stream"],x["uid"],x["kind"]) for x in items}
        self.assertEqual(visible,{("replies",22,"reply"),("bounces",24,"bounce")})
        with self.assertRaises(REVIEW.ReviewDecisionError):
            REVIEW.decide(self.c,actor_user_id="usr_b",account_id="mail_b",
                stream="replies",folder="INBOX",uidvalidity="gen-b",uid=21,
                action="ignore",reason="not a reply stream message")
        with self.assertRaises(REVIEW.ReviewDecisionError):
            REVIEW.decide(self.c,actor_user_id="usr_b",account_id="mail_b",
                stream="replies",folder="INBOX",uidvalidity="gen-b",uid=25,
                action="ignore",reason="internal company copy")


if __name__=="__main__":unittest.main()
