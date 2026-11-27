"""Synthetic pre-referral customer history; no live mail, contacts or browsing."""
import unittest
from unittest.mock import patch
import tempfile
import os
import db

import lanjing_historical_referral_intelligence as R
import lanjing_development_activation_service as W
import lanjing_verified_research_outreach_service as OUT


def _history(restricted=True):
    addresses=["suppliers@synthetic-polymer.test",
               "tom@example.synthetic-polymer.test"]
    return {
        "contacts":[
            {"legacy_contact_id":"OLD-SALES","name":"Michael Broker",
             "role":"Sales Manager","email_addresses":["sales@synthetic-polymer.test"],
             "legacy_is_do_not_send":False},
            {"legacy_contact_id":"OLD-PUR","name":"Thomas Buyer",
             "role":"Purchasing / referred by Michael","email_addresses":[addresses[1]],
             "legacy_is_do_not_send":False},
        ],
        "evidence":[
            {"evidence_id":"LUOKE:SYNTH-1","observed_at":"2026-09-11",
             "direction":"inbound","evidence_kind":"customer_reply",
             "summary":"Please send an email to these addresses: suppliers@synthetic-polymer.test "
                       "tom@example.synthetic-polymer.test"},
            {"evidence_id":"LUOKE:SYNTH-2","observed_at":"2026-09-21",
             "direction":"out","evidence_kind":"luoke_sales_event",
             "summary":"Followup was sent to Thomas Buyer and the supplier inbox"},
            {"evidence_id":"LUOKE:SYNTH-3","observed_at":"",
             "direction":"","evidence_kind":"company_profile",
             "summary":"Synthetic Polymer manufactures additives for industrial use."},
        ],
        "restrictions":([{"severity":"hard_block","channel":"email",
                          "address":addresses[1],"evidence_ref":"SYNTH:BAN"}]
                        if restricted else []),
    }


class HistoricalReferralIntelligenceTests(unittest.TestCase):
    def setUp(self):
        self.customer={"id":"CUS-SYN","name":"Synthetic Polymer",
                       "domain":"synthetic-polymer.test","country":"Germany"}
        self.gateway={"id":"CON-GATE","email":"info@synthetic-polymer.test",
                      "source":"Agent官网研究:https://synthetic-polymer.test/contact",
                      "verify_result":"通过","email_mx":1,"verified_at":"2026-10-27",
                      "is_do_not_send":0}

    def test_named_procurement_known_and_generic_gateway_cannot_reset_referral(self):
        h=_history()
        r=R.explicit_referral(h,company_domain="synthetic-polymer.test")
        self.assertTrue(r["known"])
        self.assertFalse(r["has_buyer_route"])
        self.assertEqual(len(r["targets"]),1) # off-domain address is not a safe route
        self.assertTrue(R.recipient_block(
            h,company_domain="synthetic-polymer.test",
            to_addr="info@synthetic-polymer.test"))
        self.assertIsNone(R.recipient_block(
            h,company_domain="synthetic-polymer.test",
            to_addr="suppliers@synthetic-polymer.test"))

    def test_exact_referred_named_buyer_is_preferred_to_gateway_when_eligible(self):
        h=_history(False)
        h["evidence"][0]["summary"]=(
            "Please send an email to these addresses: suppliers@synthetic-polymer.test "
            "tom@synthetic-polymer.test")
        h["contacts"][1]["email_addresses"]=["tom@synthetic-polymer.test"]
        with patch.object(W.FIRST,"_restriction_errors",return_value=[]):
            # Historical route may be staged, but must undergo independent
            # current MX and restriction verification before any new draft.
            choice=W.contact_choice(h,self.customer,conn=None)
            self.assertEqual(choice[2],"tom@synthetic-polymer.test")
            self.assertIsNotNone(choice[1])
        info=R.provider_history_pack(h,company_domain="synthetic-polymer.test")
        self.assertTrue(info["explicit_customer_referral"]["known"])
        self.assertTrue(any("Followup was sent" in x["summary"] for x in
                            info["chronological_events_most_recent_first"]))
        self.assertIn("manufactures additives",info["archived_company_background"])
        self.assertTrue(info["archive_contact_ledger"])

    def test_false_forward_or_outbound_only_does_not_create_referral(self):
        h=_history()
        h["evidence"]=[{**h["evidence"][0],"direction":"out"}]
        self.assertFalse(R.explicit_referral(
            h,company_domain="synthetic-polymer.test")["known"])

    def _actual_correspondents(self):
        return {
            "contacts":[
                {"legacy_contact_id":"OLD-COMBINED","name":"A / B",
                 "role":"Legacy combined contact record",
                 "legacy_is_do_not_send":True,
                 "email_addresses":["owner@synthetic-polymer.test"]},
                {"legacy_contact_id":"OLD-IND-1","name":"Morgan Example",
                 "role":"Commercial lead","legacy_is_do_not_send":False,
                 "email_addresses":["owner@synthetic-polymer.test"]},
                {"legacy_contact_id":"OLD-IND-2","name":"Jordan Example",
                 "role":"General Coordinator","legacy_is_do_not_send":False,
                 "email_addresses":["coordinator@synthetic-polymer.test"]},
            ],
            "evidence":[
                {"evidence_id":"LUOKE:inbound_email:INB-A:customer_reply",
                 "evidence_kind":"customer_reply","direction":"in",
                 "observed_at":"2026-09-29",
                 "summary":"We can discuss products and pricing.\nRegards,\n"
                           "Morgan Example\nowner@synthetic-polymer.test\n"
                           "From: Alex <alex@legacy.invalid>\nold quote"},
                {"evidence_id":"LUOKE:inbound_email:INB-B:customer_reply",
                 "evidence_kind":"customer_reply","direction":"in",
                 "observed_at":"2026-09-30",
                 "summary":"Please revise your distributor pricing.\nRegards,\n"
                           "Jordan Example\ncoordinator@synthetic-polymer.test"},
                {"evidence_id":"LUOKE:inbound_email:INB-C:customer_reply",
                 "evidence_kind":"customer_reply","direction":"out",
                 "observed_at":"2026-10-02",
                 "summary":"Quoted owner@synthetic-polymer.test"},
            ],
            "restrictions":[
                {"severity":"hard_block","channel":"email",
                 "address":"owner@synthetic-polymer.test",
                 "reason":"retired combined card, individual remains"},
            ],
        }

    def test_real_repliers_must_not_be_reasked_through_generic_rd_mail(self):
        history=self._actual_correspondents()
        respondents=R.prior_reply_correspondents(
            history,company_domain=self.customer["domain"])
        self.assertEqual({r["email"] for r in respondents},{
            "owner@synthetic-polymer.test",
            "coordinator@synthetic-polymer.test"})
        bad=R.redundant_contact_request(
            history,company_domain=self.customer["domain"],
            recipient="research@synthetic-polymer.test",
            draft_body="Would your team be the right contact for supplier"
                       " evaluation, or could you point me to the colleague?"
        )
        self.assertTrue(bad["blocked"])
        self.assertFalse(R.redundant_contact_request(
            history,company_domain=self.customer["domain"],
            recipient="research@synthetic-polymer.test",
            draft_body="Can you advise the technical requirements for this project?"
        )["blocked"])
        self.assertFalse(R.redundant_contact_request(
            history,company_domain=self.customer["domain"],
            recipient="owner@synthetic-polymer.test",
            draft_body="Could you connect me with the purchasing colleague?"
        )["blocked"])

    def test_reply_routing_prefers_verified_product_price_request_to_rd_inbox(self):
        h=self._actual_correspondents()
        h["evidence"][0]["summary"]=(
            "Our masterbatch needs light stabilizers, please provide "
            "your best FOB prices for these products.\n"
            "Regards,\nMorgan Example\nowner@synthetic-polymer.test")
        with tempfile.TemporaryDirectory() as folder:
            c=db.get_conn(os.path.join(folder,"mock.db"));db.init_db(c)
            c.execute("""INSERT INTO customers(id,name,domain,status)
                VALUES('CUS-SYN','Synthetic Polymer',
                       'synthetic-polymer.test','已发邮件')""")
            data=[
                ("CON-GATE","research@synthetic-polymer.test",
                 "R&D mailbox","Agent官网研究:https://synthetic-polymer.test",0),
                ("CON-REPLIER","owner@synthetic-polymer.test",
                 "Commercial lead",
                 "LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:INB-A:customer_reply",0),
                ("CON-COORD","coordinator@synthetic-polymer.test",
                 "General Coordinator",
                 "LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:INB-B:customer_reply",0),
            ]
            for cid,email,role,source,banned in data:
                c.execute("""INSERT INTO contacts(
                    id,customer_id,email,name,role,source,verify_result,
                    email_mx,verified_at,is_do_not_send)
                    VALUES(?,'CUS-SYN',?, 'Synthetic Contact',?,?,
                           '通过',1,'2026-10-02',?)""",
                    (cid,email,role,source,banned))
            prior=dict(c.execute(
                "SELECT * FROM contacts WHERE id='CON-GATE'").fetchone())
            picked=R.preferred_replied_contact(
                c,self.customer,h,previous_contact=prior)
            self.assertTrue(picked["changed"])
            self.assertEqual(picked["contact"]["id"],"CON-REPLIER")
            self.assertEqual(picked["reason"],"verified_actual_historical_reply")
            self.assertIn("coordinator@synthetic-polymer.test",
                          picked["other_correspondents"])
            self.assertIsNone(R.relationship_first_touch_block(
                c,self.customer,h,"owner@synthetic-polymer.test"))
            self.assertTrue(R.relationship_first_touch_block(
                c,self.customer,h,"research@synthetic-polymer.test"))
            kept=R.preferred_replied_contact(
                c,self.customer,h,previous_contact=picked["contact"])
            self.assertFalse(kept["changed"])
            c.execute(
                "UPDATE contacts SET is_do_not_send=1 WHERE id='CON-REPLIER'")
            next_choice=R.preferred_replied_contact(
                c,self.customer,h,previous_contact=prior)
            self.assertEqual(next_choice["contact"]["id"],"CON-COORD")
            c.execute(
                "UPDATE contacts SET email_mx=0 WHERE id='CON-COORD'")
            no_route=R.preferred_replied_contact(
                c,self.customer,h,previous_contact=prior)
            self.assertFalse(no_route["changed"])
            self.assertEqual(no_route["reason"],
                             "past_repliers_not_independently_verified")
            c.close()

    def test_referral_followup_hold_preserves_all_email_sending_fields(self):
        history=self._actual_correspondents()
        with tempfile.TemporaryDirectory() as work:
            conn=db.get_conn(os.path.join(work,"mock.db"))
            db.init_db(conn)
            conn.execute(
                """INSERT INTO customers(id,name,domain,status,created_at)
                   VALUES('CUS-SYN','Synthetic Polymer',
                          'synthetic-polymer.test','已发邮件','now')""")
            conn.execute(
                """CREATE TABLE lanjing_history_links(
                   lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT)""")
            conn.execute(
                """INSERT INTO lanjing_history_links VALUES('CUS-SYN','OLD-SYN')""")
            conn.execute(
                """INSERT INTO tasks(id,customer_id,task_type,processing_state,
                   kind,status,due_date,note,created_at)
                   VALUES('TSK-SYN','CUS-SYN','lanjing_development_followup',
                     'awaiting_followup_approval','waiting','open','now','','now')""")
            conn.execute(
                """INSERT INTO email_outbox(id,customer_id,task_id,to_addr,
                   status,approval_status,subject,body_text,content_hash,created_at)
                   VALUES('EML-SYN','CUS-SYN','TSK-SYN',
                     'research@synthetic-polymer.test','awaiting_approval',
                     'awaiting_approval','Re: Additives',
                     'Would your team be the right contact for supplier evaluation?',
                     'unchanged','now')""")
            conn.commit()
            with patch("lanjing_initial_outreach_service._scope"),\
                 patch("lanjing_initial_outreach_service._facts",
                       return_value=(self.customer,history)),\
                 patch("email_outbox_service.compute_content_hash",
                       return_value="unchanged"):
                done=R.quarantine_redundant_followups(conn)
                repeated=R.quarantine_redundant_followups(conn)
            self.assertEqual(done["held"],1)
            self.assertEqual(repeated["held"],0)
            email=dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-SYN'").fetchone())
            self.assertEqual(email["status"],"awaiting_approval")
            self.assertEqual(email["approval_status"],"awaiting_approval")
            self.assertEqual(email["content_hash"],"unchanged")
            self.assertIsNone(email["sent_at"])
            self.assertIsNone(email["approved_at"])
            self.assertTrue(email["review_held_at"])
            self.assertEqual(conn.execute(
                "SELECT processing_state FROM tasks WHERE id='TSK-SYN'"
            ).fetchone()[0],"needs_human")
            staged=[dict(x) for x in conn.execute(
                "SELECT email,is_do_not_send,verify_result,source FROM contacts")]
            self.assertEqual(len(staged),2)
            self.assertTrue(all(x["is_do_not_send"]==1
                                and x["verify_result"]=="待核验"
                                and x["source"].startswith("LUOKE_REPLIED_CONTACT:")
                                for x in staged))
            conn.close()

    def test_referral_prevents_provider_call_to_unrelated_public_mail(self):
        with patch.object(OUT.AIP,"provider_status",return_value={
                "callable":True,"mode":"codex"}),\
             patch.object(OUT.FIRST,"_facts",return_value=(
                 self.customer,_history())),\
             patch.object(OUT.AIP,"generate_initial_outreach") as generate:
            subject,body,reason=OUT._ai_first_touch_copy(
                object(),self.customer,self.gateway)
        self.assertIsNone(subject)
        self.assertIsNone(body)
        self.assertEqual(reason,"historical_referral_already_completed")
        generate.assert_not_called()

    def test_no_historical_context_is_fail_closed(self):
        with patch.object(OUT.AIP,"provider_status",return_value={
                "callable":True,"mode":"codex"}),\
             patch.object(OUT.FIRST,"_facts",side_effect=ValueError("lost")),\
             patch.object(OUT.AIP,"generate_initial_outreach") as generate:
            result=OUT._ai_first_touch_copy(object(),self.customer,self.gateway)
        self.assertEqual(result[2],"historical_context_unavailable")
        generate.assert_not_called()

    def test_even_real_provider_cannot_reask_completed_referral(self):
        h=_history(False)
        target=h["evidence"][0]["summary"].split(" ")[-2]
        self.assertEqual(target,"suppliers@synthetic-polymer.test")
        contact={**self.gateway,"email":target,"role_class":None}
        ctx=R.provider_history_pack(h,company_domain=self.customer["domain"])
        body=("Dear Supplier Team,\n\nI am Alex from Qingdao Lanjing "
              "Chemical, an independent trading supplier in China. "
              "I understand your polymer team produces industrial compounds "
              "and may discuss antioxidant formulations. Could you please "
              "connect me with the colleague responsible for purchasing? "
              "We can offer technical information to support your evaluation. "
              "Thank you.")
        with patch.object(OUT.AIP,"provider_status",return_value={
                "callable":True,"mode":"codex"}),\
             patch.object(OUT.LBC,"provider_context",return_value={}),\
             patch.object(OUT.AIP,"generate_initial_outreach",
                          return_value={"confidence":0.96,
                            "suggested_subject":"Synthetic additive sourcing",
                            "suggested_body":body,"focus_products":[],
                            "risk_flags":[]}) as generate:
            info={}
            subject,copy,reason=OUT._ai_first_touch_copy(
                object(),self.customer,contact,warm_context={
                    "full_historical_relationship":ctx},rejection_info=info)
        self.assertEqual(reason,"ai_provider")
        self.assertTrue(subject)
        self.assertTrue(copy)
        self.assertIn("possible_repeated_procurement_referral",
                      info.get("semantic_advisories") or [])
        payload=generate.call_args.args[0]
        self.assertTrue(payload["full_historical_relationship"]
                        ["explicit_customer_referral"]["known"])
        self.assertGreater(len(payload["full_historical_relationship"]
                               ["chronological_events_most_recent_first"]),1)

    def test_agent_stages_real_referral_as_unsendable_candidate_once(self):
        with tempfile.TemporaryDirectory() as work:
            conn=db.get_conn(os.path.join(work,"mock.db"))
            db.init_db(conn)
            conn.execute(
                """INSERT INTO customers(id,name,domain,status,created_at,updated_at)
                   VALUES('CUS-SYN','Synthetic Polymer','synthetic-polymer.test',
                          '待开发','now','now')""")
            conn.commit()
            first=R.stage_explicit_referral_candidates(
                conn,self.customer,_history())
            again=R.stage_explicit_referral_candidates(
                conn,self.customer,_history())
            self.assertEqual(first["created"],1)
            self.assertEqual(again["created"],0)
            row=conn.execute("SELECT verify_result,email_mx,is_do_not_send,source "
                             "FROM contacts WHERE customer_id='CUS-SYN'").fetchone()
            self.assertEqual(row["verify_result"],"待核验")
            self.assertEqual(row["is_do_not_send"],1)
            self.assertIsNone(row["email_mx"])
            self.assertTrue(row["source"].startswith("LUOKE_REFERRAL_EVIDENCE:"))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            conn.close()

    def test_autonomous_guard_holds_only_unapproved_wrong_draft(self):
        with tempfile.TemporaryDirectory() as work:
            conn=db.get_conn(os.path.join(work,"mock.db"))
            db.init_db(conn)
            conn.execute(
                """INSERT INTO customers(id,name,domain,status,created_at,updated_at)
                   VALUES('CUS-SYN','Synthetic Polymer','synthetic-polymer.test',
                          '待开发','now','now')""")
            conn.execute("""CREATE TABLE lanjing_history_links(
                lanjing_customer_id TEXT PRIMARY KEY,
                legacy_customer_id TEXT,
                shared_identity_id TEXT,
                verified_at TEXT,verified_by TEXT,linked_at TEXT)""")
            conn.execute("""INSERT INTO lanjing_history_links(
                lanjing_customer_id,legacy_customer_id,shared_identity_id,
                verified_at,verified_by,linked_at)
                VALUES('CUS-SYN','CUS-9900','KID:CUS-9900','now','test','now')""")
            conn.execute("""INSERT INTO tasks(
                id,customer_id,task_type,kind,status,due_date,created_at,updated_at)
                VALUES('TSK-SYN','CUS-SYN','first_touch','waiting','open','now','now','now')""")
            conn.execute("""INSERT INTO tasks(
                id,customer_id,task_type,kind,status,due_date,created_at,updated_at)
                VALUES('TSK-SYN-2','CUS-SYN','first_touch','waiting','open','now','now','now')""")
            for eid,status,approval in (
                ("EML-UNAPPROVED","awaiting_approval","awaiting_approval"),
                ("EML-APPROVED","scheduled","approved")):
                conn.execute(
                    """INSERT INTO email_outbox(
                        id,customer_id,task_id,to_addr,status,approval_status,
                        content_hash,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,'unchanged-hash','now','now')""",
                    (eid,"CUS-SYN",("TSK-SYN" if status=="awaiting_approval"
                                     else "TSK-SYN-2"),self.gateway["email"],
                     status,approval))
            conn.commit()
            with patch("lanjing_initial_outreach_service._scope"),\
                 patch("lanjing_initial_outreach_service._facts",
                       return_value=(self.customer,_history())):
                first=R.quarantine_redundant_first_touches(conn)
                again=R.quarantine_redundant_first_touches(conn)
            self.assertEqual(first["held"],1)
            self.assertEqual(again["held"],0)
            rows={r["id"]:dict(r) for r in conn.execute(
                "SELECT id,status,review_held_at,content_hash FROM email_outbox")}
            self.assertTrue(rows["EML-UNAPPROVED"]["review_held_at"])
            self.assertIsNone(rows["EML-APPROVED"]["review_held_at"])
            self.assertEqual(rows["EML-APPROVED"]["status"],"scheduled")
            self.assertTrue(all(x["content_hash"]=="unchanged-hash"
                                for x in rows.values()))
            conn.close()


if __name__=="__main__":
    unittest.main()
