"""M7-06: original AI tools never reuse an unscoped mailbox ID (fictional DB)."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException,Request

import db
import router_email as ROUTE
import multi_sales_legacy_ai_guard_m706 as GUARD
import multi_sales_imap_integrity_m708 as IMAP_INTEGRITY


class LegacyAIProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m706_legacy_ai_")
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"fictional.sqlite"
        conn=self.connect()
        db.init_db(conn)
        conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
           VALUES('usr_other','other@example.test','Fictional Colleague',
                  'sales','active')""")
        conn.execute("""INSERT INTO customers(id,name,owner_user_id,status)
            VALUES('CUS-OLD','Fictional historic client','usr_alex','已回复'),
                  ('CUS-OTHER','Fictional employee client','usr_other','已回复')""")
        conn.execute("""INSERT INTO channel_accounts(id,company_id,channel,
            address_normalized,verification_status,enabled)
            VALUES('MAIL-OTHER','LANJING','email','other@example.test','verified',1)""")
        conn.execute("""INSERT INTO user_channel_bindings(user_id,account_id,
            permission,is_default,active)
            VALUES('usr_other','MAIL-OTHER','owner',1,1)""")
        self.inbound(conn,"OLD",customer="CUS-OLD",account=None,
            address="info@lanjingchemical.com")
        self.inbound(conn,"OTHER",customer="CUS-OTHER",account="MAIL-OTHER",
            address="other@example.test")
        self.inbound(conn,"FOREIGN-BOX",customer="CUS-OLD",account="MAIL-OTHER",
            address="other@example.test")
        self.inbound(conn,"FORGED",customer="CUS-OLD",account=None,
            address="alex@lanjingchemical.com",source="人工登记")
        conn.commit();conn.close()
        self.db_patch=patch.object(ROUTE,"get_conn",side_effect=self.connect)
        self.db_patch.start();self.addCleanup(self.db_patch.stop)
        self.brand_patch=patch.object(ROUTE.LBC,"PUBLIC_BRAND","lanjing")
        self.brand_patch.start();self.addCleanup(self.brand_patch.stop)

    def connect(self):
        c=sqlite3.connect(self.path)
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    def inbound(self,conn,label,*,customer,account,address,source=GUARD.LEGACY_SYNC_SOURCE):
        eid="EVT-"+label;iid="INB-"+label
        mid="<"+label+"@example.test>"
        conn.execute("""INSERT INTO events(id,customer_id,channel,direction,
            event_type,subject,body,source,source_hash,message_id,occurred_at_bj)
            VALUES(?,?,'email','in','客户回复',?,?,?,?,?,
                   '2026-11-04 09:30:00')""",
            (eid,customer,"Re: synthetic "+label,"Only fictional content",
             source,IMAP_INTEGRITY.source_hash("INBOX","111",label,mid),mid))
        conn.execute("""INSERT INTO email_inbound(
            id,event_id,customer_id,mailbox_account_id,kind,match_status,
            imap_folder,imap_uidvalidity,imap_uid,to_json,cc_json,
            references_json,attachments_json,body_truncated,message_id,
            from_addr,subject,body_text,received_at_bj,created_at)
            VALUES(?,?,?,?,'reply','applied','INBOX','111',?,
                   ?,'[]','[]','[]',0,?,
                   'buyer@example.test',?,'Only fictional content',
                   '2026-11-04 09:30:00','2026-11-04 09:30:00')""",
            (iid,eid,customer,account,label,json.dumps([address]),
             mid,"Re: synthetic "+label))
        return iid

    def website_inbound(self,conn,label="WEB",*,email="form@example.test"):
        iid="INB-"+label;eid="EVT-"+label
        conn.execute("""INSERT INTO events(id,customer_id,channel,direction,
            event_type,subject,body,source,occurred_at_bj)
            VALUES(?,'CUS-OLD','web_form','in','询价','Website inquiry - test',
                'Fictional form content','lanjingchemical.com website form',
                '2026-11-08 10:30:00')""",(eid,))
        conn.execute("""INSERT INTO website_inbound(id,remote_message_id,
            company,email,customer_id,event_id,status,created_at)
            VALUES(?,85,'Fictional Company',?,'CUS-OLD',?,'applied',
                '2026-11-08 10:30:00')""",("WEB-"+label,email,eid))
        conn.execute("""INSERT INTO email_inbound(id,event_id,customer_id,
            kind,match_status,imap_folder,imap_uidvalidity,imap_uid,
            from_addr,subject,body_text,body_truncated,created_at)
            VALUES(?,?,'CUS-OLD','reply','applied','website-form',
                   'lanjingchemical-v1','85',?,'Website inquiry - test',
                   'Fictional form content',0,'2026-11-08 10:30:00')""",
            (iid,eid,email))
        return iid

    @staticmethod
    def request(uid="usr_alex"):
        r=Request({"type":"http","method":"POST",
                   "path":"/api/email-inbound/INB-OLD/analyze",
                   "headers":[]})
        r.state.crm_user_id=uid
        r.state.crm_user_role="admin" if uid=="usr_alex" else "sales"
        return r

    def test_legacy_imap_source_readable_without_mailbox_id_but_not_other_user(self):
        with self.connect() as conn:
            valid=GUARD.authorized_inbound(conn,"usr_alex","INB-OLD")
            self.assertIsNone(valid["mailbox_account_id"])
            self.assertEqual(valid["proof_source"],GUARD.LEGACY_SYNC_SOURCE)
            valid_other=GUARD.authorized_inbound(conn,"usr_other","INB-OTHER")
            self.assertEqual(valid_other["mailbox_account_id"],"MAIL-OTHER")
            for actor,iid in (("usr_alex","INB-OTHER"),
                              ("usr_other","INB-OLD"),
                              ("usr_alex","INB-FOREIGN-BOX"),
                              ("usr_alex","INB-FORGED")):
                with self.assertRaises(HTTPException,
                    msg=f"{actor} should not use {iid}"):
                    GUARD.authorized_inbound(conn,actor,iid)
            conn.execute("UPDATE customers SET owner_user_id='usr_other' WHERE id='CUS-OLD'")
            with self.assertRaises(HTTPException):
                GUARD.authorized_inbound(conn,"usr_alex","INB-OLD")
            # A transfer of the customer does not transfer historic NULL
            # mailbox rights to the new owner.
            with self.assertRaises(HTTPException):
                GUARD.authorized_inbound(conn,"usr_other","INB-OLD")

    def test_legacy_status_shows_only_current_owner_original_mail_not_colleague(self):
        with self.connect() as conn:
            for label,cid in (("OLD","CUS-OLD"),("OTHER","CUS-OTHER")):
                conn.execute("""INSERT INTO email_reply_analysis(id,
                    inbound_id,customer_id,provider,prompt_version,input_hash,
                    status,summary,requested_products_json,risk_flags_json)
                    VALUES(?,?,?,'fake','p1',?,'analyzed',?,'[]','[]')""",
                    ("AI-"+label,"INB-"+label,cid,"hash-"+label,
                     "REDACTED_"+label))
        alex=ROUTE.email_ai_status(self.request("usr_alex"),compact=1)
        other=ROUTE.email_ai_status(self.request("usr_other"),compact=1)
        self.assertEqual(len(alex["recent"]),1)
        self.assertEqual(len(other["recent"]),1)
        self.assertIn("REDACTED_OLD",str(alex))
        self.assertNotIn("REDACTED_OTHER",str(alex))
        self.assertNotIn("REDACTED_OLD",str(other))
        self.assertNotIn("provider_call_audits",alex)

    def test_original_bulk_only_processes_own_historic_provenance_at_most_five(self):
        with self.connect() as conn:
            for i in range(8):
                self.inbound(conn,"OLD"+str(i),customer="CUS-OLD",
                    account=None,address="alex@lanjingchemical.com")
        seen=[]
        def fake(conn,iid,*,create_draft,feedback=None,actor):
            seen.append((iid,actor,create_draft))
            return {"status":"needs_review","created_draft":False,
                    "reply_outbox_id":None}
        with (patch.object(ROUTE.AIP,"provider_enabled",return_value=True),
              patch.object(ROUTE.EAIS,"analyze_inbound",side_effect=fake),
              patch.object(ROUTE.EAISYNC,"sync_once",
                           side_effect=AssertionError("global worker forbidden"))):
            response=ROUTE.analyze_pending_email_replies(self.request())
        self.assertEqual(response["checked"],5)
        self.assertEqual(response["analyzed"],5)
        self.assertEqual(response["needs_review"],5)
        self.assertEqual(response["drafts_created"],0)
        self.assertEqual(len(seen),5)
        self.assertTrue(all(actor=="usr_alex" for _,actor,_ in seen))
        self.assertFalse(any(iid in {"INB-OTHER","INB-FOREIGN-BOX","INB-FORGED"}
                             for iid,_,_ in seen))

    def test_ignore_is_scoped_idempotent_and_scheduled_draft_cannot_be_changed(self):
        url="INB-OLD"
        denied=ROUTE.EmailAIIgnoreIn(reason="fictional")
        with self.assertRaises(HTTPException):
            ROUTE.ignore_email_reply_for_ai(url,denied,self.request("usr_other"))
        answer=ROUTE.ignore_email_reply_for_ai(url,denied,self.request())
        self.assertEqual(answer["changed"],1)
        repeat=ROUTE.ignore_email_reply_for_ai(url,denied,self.request())
        self.assertEqual(repeat["changed"],0)
        with self.connect() as c:
            self.assertIsNotNone(c.execute(
                "SELECT id FROM email_inbound WHERE id=?",(url,)).fetchone())
            self.assertIsNotNone(c.execute(
                "SELECT id FROM events WHERE id='EVT-OLD'").fetchone())
            c.execute("UPDATE email_inbound SET ai_ignored_at=NULL WHERE id=?",(url,))
            c.execute("""INSERT INTO email_outbox(id,customer_id,
                reply_to_inbound_id,mailbox_account_id,status,approval_status,
                approved_at,email_mcp_msgid)
                VALUES('EML-PREV','CUS-OLD','INB-OLD',NULL,'scheduled','approved',
                '2026-11-04 09:45:00','sealed-broker-job')""")
        with (patch.object(ROUTE.EAIS,"reanalyze_inbound",
                           side_effect=AssertionError("Must not call")) as ai,
              patch.object(ROUTE.AIP,"provider_enabled",return_value=True)):
            with self.assertRaises(HTTPException) as denied:
                ROUTE.reanalyze_email_reply(
                    url,ROUTE.EmailAIReanalyzeIn(
                        feedback="Fictional opinion about the client"),self.request())
            self.assertEqual(denied.exception.status_code,409)
            ai.assert_not_called()
        with self.assertRaises(HTTPException) as denied:
            ROUTE.ignore_email_reply_for_ai(url,ROUTE.EmailAIIgnoreIn(),self.request())
        self.assertEqual(denied.exception.status_code,409)
        with self.connect() as c:
            row=c.execute("SELECT status,email_mcp_msgid FROM email_outbox WHERE id='EML-PREV'").fetchone()
            self.assertEqual(tuple(row),("scheduled","sealed-broker-job"))

    def test_website_form_can_be_ignored_without_relaxing_imap_or_ai_gate(self):
        with self.connect() as c:
            iid=self.website_inbound(c)
        with self.connect() as c:
            with self.assertRaises(HTTPException) as strict:
                GUARD.authorized_inbound(c,"usr_alex",iid)
            self.assertEqual(strict.exception.status_code,409)
        with self.assertRaises(HTTPException) as foreign:
            ROUTE.ignore_email_reply_for_ai(iid,ROUTE.EmailAIIgnoreIn(),
                                            self.request("usr_other"))
        self.assertEqual(foreign.exception.status_code,404)
        answer=ROUTE.ignore_email_reply_for_ai(iid,ROUTE.EmailAIIgnoreIn(),
                                              self.request())
        self.assertEqual(answer["changed"],1)
        self.assertEqual(ROUTE.ignore_email_reply_for_ai(
            iid,ROUTE.EmailAIIgnoreIn(),self.request())["changed"],0)
        with self.connect() as c:
            self.assertIsNotNone(c.execute(
                "SELECT ai_ignored_at FROM email_inbound WHERE id=?",
                (iid,)).fetchone()[0])
            self.assertEqual(c.execute(
                "SELECT count(*) FROM website_inbound WHERE event_id='EVT-WEB'"
                ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT count(*) FROM events WHERE id='EVT-WEB'"
                ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox WHERE reply_to_inbound_id=?",
                (iid,)).fetchone()[0],0)
        with self.assertRaises(HTTPException) as strict_after:
            with self.connect() as c:
                GUARD.authorized_inbound(c,"usr_alex",iid,allow_ignored=True)
        self.assertEqual(strict_after.exception.status_code,409)

    def test_website_form_ignore_requires_exact_original_record(self):
        with self.connect() as c:
            iid=self.website_inbound(c,label="WEB-NO-PROOF")
            c.execute("UPDATE website_inbound SET event_id=NULL WHERE id=?",
                      ("WEB-WEB-NO-PROOF",))
        with self.assertRaises(HTTPException) as no_proof:
            ROUTE.ignore_email_reply_for_ai(iid,ROUTE.EmailAIIgnoreIn(),
                                            self.request())
        self.assertEqual(no_proof.exception.status_code,404)
        with self.connect() as c:
            c.execute("UPDATE website_inbound SET event_id=? WHERE id=?",
                      ("EVT-WEB-NO-PROOF","WEB-WEB-NO-PROOF"))
            c.execute("UPDATE email_inbound SET from_addr='forged@example.test' WHERE id=?",
                      (iid,))
        with self.assertRaises(HTTPException) as forged:
            ROUTE.ignore_email_reply_for_ai(iid,ROUTE.EmailAIIgnoreIn(),
                                            self.request())
        self.assertEqual(forged.exception.status_code,409)

    def test_created_draft_wrong_mailbox_or_author_is_rolled_back(self):
        def forged(conn,iid,*,actor):
            conn.execute("""INSERT INTO email_outbox(id,customer_id,
                reply_to_inbound_id,mailbox_account_id,sales_owner_user_id,
                status,approval_status)
                VALUES('EML-FORGED','CUS-OLD',?,'MAIL-OTHER','usr_other',
                    'awaiting_approval','awaiting_approval')""",(iid,))
            return {"status":"analyzed","created_draft":True,
                    "reply_outbox_id":"EML-FORGED"}
        with patch.object(ROUTE.EAIS,"create_draft_from_current_analysis",
                          side_effect=forged):
            with self.assertRaises(HTTPException) as denied:
                ROUTE.create_email_draft_from_current_analysis(
                    "INB-OLD",self.request())
            self.assertEqual(denied.exception.status_code,409)
        with self.connect() as c:
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE id='EML-FORGED'"
                ).fetchone()[0],0)

    def test_old_ai_cannot_claim_unrelated_draft_or_revamp_existing_review(self):
        with (patch.object(ROUTE.EAIS,"create_draft_from_current_analysis",
                           return_value={"status":"analyzed",
                               "reply_outbox_id":"EML-OTHER-CUSTOMER"}) as draft):
            with self.assertRaises(HTTPException) as denied:
                ROUTE.create_email_draft_from_current_analysis(
                    "INB-OLD",self.request())
            self.assertEqual(denied.exception.status_code,409)
            draft.assert_called_once()
        with self.connect() as c:
            c.execute("""INSERT INTO email_outbox(
                id,customer_id,reply_to_inbound_id,mailbox_account_id,
                sales_owner_user_id,status,approval_status)
                VALUES('EML-OLD-REVIEW','CUS-OLD','INB-OLD',NULL,
                       'usr_alex','awaiting_approval','awaiting_approval')""")
        with (patch.object(ROUTE.EAIS,"analyze_inbound",
                           side_effect=AssertionError("AI must not alter old review")) as ai,
              patch.object(ROUTE.AIP,"provider_enabled",return_value=True)):
            with self.assertRaises(HTTPException) as denied:
                ROUTE.analyze_email_reply(
                    "INB-OLD",ROUTE.EmailAIAnalyzeIn(
                        feedback="Reconsider this unapproved response"),
                    self.request())
            self.assertEqual(denied.exception.status_code,409)
            ai.assert_not_called()
        with self.connect() as c:
            row=c.execute(
                "SELECT status,approval_status FROM email_outbox WHERE id='EML-OLD-REVIEW'"
                ).fetchone()
            self.assertEqual(tuple(row),("awaiting_approval","awaiting_approval"))

    def test_failed_provider_cannot_commit_a_partial_outbox(self):
        def partial(conn,iid,*,create_draft,feedback,actor):
            conn.execute("""INSERT INTO email_outbox(
                id,customer_id,reply_to_inbound_id,mailbox_account_id,
                sales_owner_user_id,status,approval_status)
                VALUES('EML-PARTIAL','CUS-OLD',?,NULL,'usr_alex',
                    'awaiting_approval','awaiting_approval')""",(iid,))
            raise ROUTE.EAIS.EmailAIServiceError("simulated provider failure")
        with (patch.object(ROUTE.AIP,"provider_enabled",return_value=True),
              patch.object(ROUTE.EAIS,"analyze_inbound",side_effect=partial)):
            with self.assertRaises(HTTPException) as error:
                ROUTE.analyze_email_reply("INB-OLD",
                    ROUTE.EmailAIAnalyzeIn(create_draft=True),self.request())
            self.assertEqual(error.exception.status_code,503)
        with self.connect() as c:
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox WHERE id='EML-PARTIAL'"
                ).fetchone()[0],0)

    def test_retired_luoke_ai_status_retains_original_read_contract(self):
        with (patch.object(ROUTE.LBC,"PUBLIC_BRAND","luoke"),
              patch.object(ROUTE.EAISYNC,"status",
                  return_value={"pending":[],"recent":[],
                                "provider":{"configured":False}}) as original,
              patch.object(ROUTE.AIP,"recent_provider_call_audits",
                           return_value=[])):
            result=ROUTE.email_ai_status(self.request(),compact=1)
        original.assert_called_once()
        self.assertTrue(result["compact"])
        self.assertEqual(result["recent"],[])


if __name__=="__main__":
    unittest.main()
