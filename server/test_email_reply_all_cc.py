"""Reply-all safety: use real inbound To/CC, not AI/body guesses."""
from __future__ import annotations
import json
import os
import tempfile
import unittest

import db
import email_ai_service as EAIS
import email_reply_all_recipients as R
import email_outbox_service as EOS


class ReplyAllRecipientTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="replyall-",suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.c=db.get_conn(self.path)
        db.init_db(self.c)
        self.c.execute(
            "INSERT INTO customers (id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("CUS-W","WPS s.r.l.","已回复",db.now_str(),db.now_str()))
        self.c.execute(
            "INSERT INTO contacts (id,customer_id,name,email,role) VALUES(?,?,?,?,?)",
            ("CON-W","CUS-W","Massimiliano","massimiliano.brusa@wps-italy.com","sales"))
        self.c.execute(
            """INSERT INTO email_inbound(
                id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                from_addr,from_name,to_json,cc_json,references_json,subject,
                body_text,attachments_json,received_at_bj,kind,match_status,
                customer_id,contact_id,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("INB-W","INBOX","1","333","<wps-msg@wps-italy.com>","<wps-msg@wps-italy.com>",
             "massimiliano.brusa@wps-italy.com","Massimiliano Brusa",
             json.dumps(["alex@lanjingchemical.com"]),
             json.dumps(["acquisti@wps-italy.com"]),"[]",
             "Re: Polymer additives sourcing","I included in cc my colleague of purchasing department.",
             "[]","2026-10-23 21:03:46","reply","applied","CUS-W","CON-W",db.now_str(),db.now_str()))
        self.c.commit()

    def tearDown(self):
        self.c.close()
        if os.path.exists(self.path):os.unlink(self.path)

    def inbound(self):
        return dict(self.c.execute("SELECT * FROM email_inbound WHERE id='INB-W'").fetchone())

    def test_real_wps_original_header_preserves_purchasing_cc(self):
        self.assertEqual(R.reply_all_cc(self.c,self.inbound(),"massimiliano.brusa@wps-italy.com"),"acquisti@wps-italy.com")

    def test_generation_writes_cc_into_original_reply_before_approval(self):
        i=self.inbound()
        eid=EAIS._create_reply_draft(self.c,i,{
            "risk_flags":[],"reply_subject":"Re: Polymer additives sourcing",
            "reply_body":"Thank you. I will provide the offer."},
            enforce_approval_budget=False)
        self.assertIsNotNone(eid)
        row=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone())
        self.assertEqual(row["cc"],"acquisti@wps-italy.com")
        self.assertEqual(row["to_addr"],"massimiliano.brusa@wps-italy.com")
        self.assertEqual(row["status"],"awaiting_approval")
        self.assertIsNone(row["sent_at"])
        self.assertIsNone(row["approved_at"])
        self.assertEqual(row["content_hash"],EOS.compute_content_hash(row))

    def test_reply_all_includes_other_external_to_and_cc_but_excludes_self_and_duplicates(self):
        i=self.inbound()
        i["to_json"]=json.dumps(["Alex <alex@lanjingchemical.com>","other.buy@wps-italy.com"])
        i["cc_json"]=json.dumps(["acquisti@wps-italy.com","A <Acquisti@wps-italy.com>",
                  "alexli@luokechem.com","massimiliano.brusa@wps-italy.com"])
        self.assertEqual(R.reply_all_cc(self.c,i,"massimiliano.brusa@wps-italy.com"),
                         "other.buy@wps-italy.com, acquisti@wps-italy.com")

    def test_blocked_or_bounced_cc_is_not_copied(self):
        self.c.execute("INSERT INTO contacts(id,customer_id,email,is_do_not_send,verify_result) VALUES (?,?,?,?,?)",
                       ("CON-B","CUS-W","acquisti@wps-italy.com",1,"退信"))
        self.c.commit()
        self.assertIsNone(R.reply_all_cc(self.c,self.inbound(),"massimiliano.brusa@wps-italy.com"))

    def test_no_guessing_from_body_or_invalid_addresses(self):
        i=self.inbound()
        i["cc_json"]=json.dumps([])
        i["body_text"]="I have copied acquisti@wps-italy.com and ceo@example.com"
        self.assertIsNone(R.reply_all_cc(self.c,i,"massimiliano.brusa@wps-italy.com"))
        i["cc_json"]=json.dumps(["invalid","someone@example.com"])
        self.assertIsNone(R.reply_all_cc(self.c,i,"massimiliano.brusa@wps-italy.com"))

    def test_legacy_quote_cc_does_not_erase_original_cc(self):
        i=self.inbound()
        eid=EAIS._create_reply_draft(self.c,i,{
            "risk_flags":[],"reply_subject":"Re: AO quote",
            "reply_body":"AO-168: USD 3.05/kg FOB Qingdao",
            "quote_draft":True},enforce_approval_budget=False)
        row=self.c.execute("SELECT cc FROM email_outbox WHERE id=?",(eid,)).fetchone()
        self.assertIn("acquisti@wps-italy.com",row["cc"])


if __name__=="__main__": unittest.main()
