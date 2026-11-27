"""Communication V2 P0-P3: synthetic-only regression and policy boundaries.

No live network, CRM writes, scheduling, billing or sender invocation.
"""
from __future__ import annotations
import json
import sqlite3
import unittest
from pathlib import Path

import db
import communication_evidence_snapshot as SNAP
import communication_stage_projector as STAGE
import communication_strategy_policy as STRATEGY
import communication_quality_gate as QA
import communication_evidence_adapters as EVIDENCE

NOW="2026-11-10T18:00:00+08:00"


def _fixture(snapshot, **changes):
    out=dict(snapshot)
    out.update(changes)
    return out


class EvidenceSnapshotTests(unittest.TestCase):
    def test_quality_shadow_marks_robotic_first_touch_without_send_block(self):
        snapshot={
            "seller_catalog_codes":["AO-1010"],
            "supplier_options":[{"code":"AO-1010"}],
            "timeline":{},"commercial":{},"applications":[],
            "snapshot_hash":"synthetic",
        }
        decision={"channel":"email","stage":"FIRST_TOUCH",
                  "recipient_role":"named_buyer","blockers":[]}
        bad=(
            "Dear Synthetic Buyer, Your antioxidant masterbatches for "
            "recycling prompted this introduction. Our company sources "
            "and supplies AO-1010 from China. For an AO-1010 supplier "
            "evaluation, we can compare manufacturer specifications "
            "against your purchasing requirements and highlight differences "
            "for review. Is AO-1010 a grade you source?")
        good=(
            "Dear Synthetic Buyer, I noticed your antioxidant masterbatches "
            "for recycling. I'm with Qingdao Lanjing Chemical, and we "
            "source and supply AO-1010 from China. Does your team "
            "source AO-1010 for those masterbatches? If so, I can check "
            "what product specifications are available to share.")
        title="AO-1010 for synthetic polymer masterbatch"
        outdated=QA.evaluate(snapshot,decision,{"subject":title,"body":bad})
        improved=QA.evaluate(snapshot,decision,{"subject":title,"body":good})
        self.assertEqual(outdated["decision"],"REVISE")
        self.assertIn("premature_supplier_evaluation_opening",outdated["voice_issues"])
        self.assertIn("bureaucratic_specification_comparison",outdated["voice_issues"])
        self.assertLess(outdated["score_total"],improved["score_total"])
        self.assertEqual(improved["voice_issues"],[])
        self.assertEqual(outdated["hard_blockers"],[])
        self.assertTrue(outdated["voice_quality_advisory_only"])
        self.assertEqual(outdated["send_permission"],"none")
        real_quotation=QA.evaluate(snapshot,{**decision,"stage":"REPLIED_CLARIFY"},
                                   {"subject":title,"body":bad})
        self.assertNotIn("premature_supplier_evaluation_opening",
                         real_quotation["voice_issues"])

    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.c.execute("""INSERT INTO customers(
          id,name,domain,country,status,owner_user_id,excluded)
          VALUES('CUS-FAKE','Fictional Polymer Pipe Co.',
          'fictionalpipes.example','Example','待开发','usr_alex',0)""")
        self.c.execute("""INSERT INTO customers(
          id,name,domain,country,status,owner_user_id,excluded)
          VALUES('CUS-OTHER','Unrelated Synthetic Co.',
          'unrelated.example','Example','待开发','usr_alex',0)""")
        self.c.execute("""INSERT INTO contacts(
          id,customer_id,name,role,role_class,email,
          email_mx,verify_result,is_do_not_send,source)
          VALUES('CON-GW','CUS-FAKE',NULL,'Sales','转介',
          'sales@fictionalpipes.example',1,'通过',0,'官网')""")
        self.c.execute("""INSERT INTO contacts(id,customer_id,name,email)
          VALUES('CON-OTHER','CUS-OTHER','Other Employee',
          'person@unrelated.example')""")
        self.c.execute("""INSERT INTO crm_customer_intake(
          id,customer_id,owner_user_id,request_key,source,status,created_at,updated_at)
          VALUES('INT-FAKE','CUS-FAKE','usr_alex','synthetic-fixture',
          'manual','accepted','2026-11-01','2026-11-01')""")
        research={"official_findings":[{"product_matches":[
          {"product_code":"AO-1010","match_type":"medium",
           "evidence":[{"source_url":"https://fictionalpipes.example/products/hdpe",
                        "matched_terms":["HDPE","pipes"]}]},
          {"product_code":"AO-1076","match_type":"medium",
           "evidence":[{"source_url":"https://fictionalpipes.example/products/hdpe",
                        "matched_terms":["HDPE","pipes"]}]},
          {"product_code":"AO-168","match_type":"medium",
           "evidence":[{"source_url":"https://fictionalpipes.example/products/hdpe",
                        "matched_terms":["HDPE","pipes"]}]},
          {"product_code":"HALS-770","match_type":"medium",
           "evidence":[{"source_url":"https://external-brand.example/not-ours",
                        "matched_terms":["HDPE"]}]}
        ]}]}
        self.c.execute("""INSERT INTO crm_intake_research_jobs(
          id,intake_id,customer_id,status,attempts,due_at,result_json,
          created_at,updated_at)
          VALUES('IRJ-FAKE','INT-FAKE','CUS-FAKE','done',1,
          '2026-11-01',?,'2026-11-01','2026-11-01')""",
          (json.dumps(research),))
        for code in ("AO-1010","AO-1076","AO-168"):
            self.c.execute("""INSERT OR IGNORE INTO products(code,name,category)
                VALUES(?,?,'Antioxidant')""",(code,code))
        self.c.commit()

    def tearDown(self):
        self.c.close()

    def snapshot(self, when=NOW):
        return SNAP.build(self.c,"CUS-FAKE","CON-GW",as_of=when)

    def _sent(self, key="EML-SYNTH", at="2026-11-01 10:00:00"):
        self.c.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,to_addr,subject,body_text,
            status,approval_status,sent_at,smtp_message_id)
            VALUES(?,'CUS-FAKE','CON-GW',
            'sales@fictionalpipes.example','Synthetic introduction','Test',
            'sent','approved',?,?)""",(key,at,"<"+key+"@fictionalpipes.example>"))
        self.c.commit()

    def _followup_task(self,kind="NO_REPLY_D7",due="2026-11-08 10:00:00"):
        markers={"NO_REPLY_D7":"第7天","NO_REPLY_D15":"第15天",
                 "NO_REPLY_D30":"第30天","QUIET_REVIEW_D90":"第90天"}
        idx=len(self.c.execute("SELECT id FROM tasks").fetchall())+1
        task="TSK-SYNTH-"+str(idx)
        task_type="low_frequency_review" if kind=="QUIET_REVIEW_D90" else "no_reply_followup"
        self.c.execute("""INSERT INTO tasks(id,customer_id,status,task_type,due_date,
            note) VALUES(?,'CUS-FAKE','open',?,?,?)""",
            (task,task_type,due,markers[kind]))
        self.c.commit()
        return task

    def test_official_source_is_not_buyer_purchase(self):
        x=self.snapshot()
        self.assertEqual(x["schema_version"],"evidence_snapshot_v1")
        self.assertIn("HDPE",[y["value"] for y in x["applications"]])
        self.assertEqual([x["code"] for x in x["supplier_options"][:2]],
                         ["AO-1010","AO-168"])
        self.assertTrue(all(not x["buyer_purchase_confirmed"]
                        for x in x["supplier_options"]))
        self.assertTrue(all("fictionalpipes.example" in e["uri"] for e in x["source_refs"]))
        self.assertEqual(x["contact"]["normalized_role"],"sales_gateway")
        self.assertFalse(x["timeline"]["sent_email_refs"])
        self.assertEqual(x["send_permission"],"none")
        self.assertTrue(x["human_approval_required"])

    def test_stable_snapshot_hash_ignores_build_time(self):
        a=self.snapshot("2026-11-10T10:00:00+08:00")
        b=self.snapshot(NOW)
        self.assertEqual(a["snapshot_hash"],b["snapshot_hash"])
        self.assertNotEqual(a["built_at_bj"],b["built_at_bj"])

    def test_cross_customer_contact_cannot_be_projected(self):
        with self.assertRaisesRegex(ValueError,"contact_not_in_customer"):
            SNAP.build(self.c,"CUS-FAKE","CON-OTHER",as_of=NOW)

    def test_firstparty_observed_at_is_stored_and_role_conflict_requires_review(self):
        self.c.execute("""UPDATE contacts SET role_class='procurement'
            WHERE id='CON-GW'""")
        self.c.commit()
        x=self.snapshot()
        self.assertTrue(all(y["observed_at"]=="2026-11-01"
                            for y in x["source_refs"]))
        self.assertEqual(x["contact"]["normalized_role"],"sales_gateway")
        self.assertEqual(x["evidence_conflicts"][0]["code"],
                         "role_vs_gateway_address_mismatch")
        d=STRATEGY.decide(x)
        self.assertIn("evidence_conflict:role_vs_gateway_address_mismatch",
                      d["blockers"])

    def test_manual_whatsapp_not_verified_transport(self):
        self.c.execute("""INSERT INTO events(id,customer_id,contact_id,channel,
            direction,source,body,created_at)
            VALUES('EVT-SYNTH','CUS-FAKE','CON-GW','other','out',
            'signed_manual_private:usr_test:whatsapp','User reports sent',
            '2026-11-03')""")
        self.c.commit()
        x=self.snapshot()
        self.assertEqual(x["timeline"]["manual_note_count"],1)
        self.assertIsNone(x["timeline"]["last_real_send_id"])
        self.assertEqual(STAGE.project(x)["stage"],"FIRST_TOUCH")

    def test_actual_smtp_required_for_first_send(self):
        self.c.execute("""INSERT INTO email_outbox(
           id,customer_id,contact_id,to_addr,status,sent_at)
           VALUES('EML-UNVERIFIED','CUS-FAKE','CON-GW',
           'sales@fictionalpipes.example','sent','2026-11-01')""")
        self.c.commit()
        self.assertIsNone(self.snapshot()["timeline"]["last_real_send_id"])

    def test_d6_does_not_unlock_d7(self):
        self._sent()
        self._followup_task(due="2026-11-07 10:00:00")
        x=self.snapshot("2026-11-07T18:00:00+08:00")
        state=STAGE.project(x)
        self.assertEqual(state["stage"],"FOLLOWUP_PENDING")
        dec=STRATEGY.decide(x)
        self.assertIn("no_external_draft_due",dec["blockers"])

    def test_d7_due_uses_stored_task_and_original_thread(self):
        self._sent()
        task=self._followup_task(due="2026-11-08 10:00:00")
        x=self.snapshot()
        state=STAGE.project(x)
        self.assertEqual(state["stage"],"NO_REPLY_D7")
        self.assertEqual(state["source_task_id"],task)
        d=STRATEGY.decide(x)
        self.assertEqual(d["thread_policy"],"reply_to_verified_outbound_parent")
        self.assertEqual(d["action"],"brief_referral_reminder")
        self.assertEqual(d["send_permission"],"none")

    def test_d30_and_d90_use_due_tasks_not_new_ai_dates(self):
        self._sent(at="2026-08-01 09:00:00")
        self._followup_task("NO_REPLY_D30","2026-11-08 09:00:00")
        x=self.snapshot()
        self.assertEqual(STAGE.project(x)["stage"],"NO_REPLY_D30")
        self.c.execute("DELETE FROM tasks")
        self.c.commit()
        self._followup_task("QUIET_REVIEW_D90","2026-11-08 09:00:00")
        x=self.snapshot()
        self.assertEqual(STAGE.project(x)["stage"],"QUIET_REVIEW_D90")
        self.assertIn("no_external_draft_due",STRATEGY.decide(x)["blockers"])

    def test_customer_reply_suppresses_no_reply(self):
        self._sent()
        self._followup_task()
        self.c.execute("""INSERT INTO email_inbound(
         id,imap_folder,imap_uid,customer_id,contact_id,kind,match_status,
         received_at_bj)
         VALUES('INB-SYNTH','INBOX',123,'CUS-FAKE','CON-GW',
         'reply','applied','2026-11-04 09:00:00')""")
        self.c.commit()
        self.assertEqual(STAGE.project(self.snapshot())["stage"],"REPLIED_CLARIFY")

    def test_d15_preserves_first_send_anchor(self):
        self._sent()
        self._sent(key="EML-SYNTH-2",at="2026-11-08 10:00:00")
        self._followup_task("NO_REPLY_D15",due="2026-11-10 10:00:00")
        x=self.snapshot("2026-11-16T18:00:00+08:00")
        self.assertEqual(x["timeline"]["first_real_send_at_bj"],
                         "2026-11-01 10:00:00")
        self.assertEqual(STAGE.project(x)["stage"],"NO_REPLY_D15")

    def test_no_overwrite_existing_approved_scheduled_outbox(self):
        self._sent()
        self._followup_task()
        self.c.execute("""INSERT INTO email_outbox(
         id,customer_id,contact_id,to_addr,status,approval_status,scheduled_at)
         VALUES('EML-SCHED','CUS-FAKE','CON-GW',
         'sales@fictionalpipes.example','scheduled','approved','2026-11-10')""")
        self.c.commit()
        self.assertEqual(STAGE.project(self.snapshot())["stage"],"FOLLOWUP_PENDING")

    def test_dnc_is_hard_stop_regardless_of_quality(self):
        self.c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-GW'")
        self.c.commit()
        snap=self.snapshot()
        self.assertEqual(STAGE.project(snap)["stage"],"PAUSED_STOPPED")
        dec=STRATEGY.decide(snap)
        result=QA.evaluate(snap,dec,{"body":"Our HDPE pipe antioxidant options are relevant. Could you connect us with purchasing?",
           "subject":"Antioxidant supply for HDPE pipes"})
        self.assertEqual(result["decision"],"BLOCK")

    def test_existing_gateway_single_cta(self):
        snap=self.snapshot()
        dec=STRATEGY.decide(snap)
        self.assertEqual(dec["primary_objective"],"confirm_procurement_owner")
        body=("I noticed your HDPE pipes. We offer AO-1010 and AO-168 "
              "for possible evaluation, subject to your requirements. "
              "I'm Alex from Qingdao Lanjing Chemical, a China-based trading "
              "supplier of polymer additives. Our technical documentation can "
              "be shared for suitable formulations and any regulatory checks. "
              "Could you please forward this to the person responsible for raw-material purchasing?")
        evaluation=QA.evaluate(snap,dec,{"subject":"Antioxidants for HDPE pipe applications","body":body})
        self.assertEqual(evaluation["decision"],"PASS_REVIEW",evaluation)
        self.assertFalse(evaluation["approval_granted"])

    def test_exact_non_numeric_seller_grades_and_no_common_word_false_positives(self):
        known={"UV-P","APP","BDP","RD","SEED","AO-1010"}
        matched=EVIDENCE.product_mentions(
            "From Alex: we can offer UV-P, BDP and APP for technical "
            "review. This app was written in March.",known)
        self.assertIn("UV-P",matched)
        self.assertIn("BDP",matched)
        self.assertIn("APP",matched)
        self.assertNotIn("RD",matched)
        self.assertNotIn("SEED",matched)
        self.assertNotIn("FR-FROM",matched)
        self.assertNotIn("APP",EVIDENCE.product_mentions(
            "The app runs from my laptop.",known))

    def test_catalog_only_grades_are_revision_not_false_hard_block(self):
        snap=self.snapshot()
        # Products are seller-authorized but no verified buyer application.
        snap["supplier_options"]=[]
        snap["applications"]=[]
        snap["seller_catalog_codes"]=["HALS-119","HALS-622","HALS-783","HALS-944"]
        decision=STRATEGY.decide(snap)
        body=("Our trading company can offer HALS-119, HALS-622, HALS-783 "
              "and HALS-944 for possible review, depending on your formulation "
              "and technical requirements. We are not claiming they are "
              "currently used at your company. Could you please forward "
              "this note to the person responsible for purchasing?")
        q=QA.evaluate(snap,decision,
                      {"subject":"HALS supply options","body":body})
        self.assertNotEqual(q["decision"],"BLOCK",q)
        self.assertIn(q["decision"],("REVISE","HOLD"),q)
        self.assertIn("catalog_only_grades_need_application_review",
                      q["reasons"])
        self.assertIn("product_catalog_dump",q["reasons"])
        self.assertEqual(q["product_code_provenance"]["HALS-783"],
                         "seller_catalog_only")
        self.assertFalse(q["approval_granted"])

    def test_catalog_only_does_not_allow_unverified_suitability(self):
        snap=self.snapshot()
        snap["supplier_options"]=[]
        snap["applications"]=[]
        decision=STRATEGY.decide(snap)
        claim=QA.evaluate(snap,decision,{"subject":"AO supply",
            "body":"AO-1010 is proven suitable for your product. "
                   "Would you like our technical specifications?"})
        self.assertEqual(claim["decision"],"BLOCK",claim)
        self.assertIn("unsupported_application_suitability_claim",
                      claim["hard_blockers"],claim)

    def test_verified_history_reference_is_not_seller_authorization(self):
        self._sent()
        self._followup_task()
        self.c.execute("""UPDATE email_outbox SET body_text=?
            WHERE id='EML-SYNTH'""",
            ("Earlier we mentioned AO-9999, but we must check our catalog. "
             "I am Alex from our trading company.",))
        self.c.commit()
        snap=self.snapshot()
        self.assertIn("AO-9999",snap["timeline"]["historical_sent_codes"])
        self.assertNotIn("FR-FROM",snap["timeline"]["historical_sent_codes"])
        self.assertNotIn("AO-9999",snap["seller_catalog_codes"])
        dec=STRATEGY.decide(snap)
        history_note=QA.evaluate(snap,dec,{"subject":"Re: prior topic",
            "body":"The earlier conversation mentioned AO-9999, which "
                   "I would need to verify. May I ask which specs matter?"})
        self.assertNotIn("outside_authorized_seller_catalog:AO-9999",
                         history_note["hard_blockers"],history_note)
        self.assertEqual(history_note["product_code_provenance"]["AO-9999"],
                         "verified_sender_history_mention")
        new_seller_claim=QA.evaluate(snap,dec,{"subject":"Re: prior topic",
            "body":"We can supply AO-9999 for your application. "
                   "Would you like a quote?"})
        self.assertIn("unverified_seller_supply_claim:AO-9999",
                      new_seller_claim["hard_blockers"],new_seller_claim)

    def test_model_self_attestation_never_proves_buyer_purchase(self):
        snap=self.snapshot()
        dec=STRATEGY.decide(snap)
        q=QA.evaluate(snap,dec,{"subject":"HDPE additive",
            "body":"Your company currently buys AO-1010.",
            "buyer_purchase_verified":True})
        self.assertIn("unverified_buyer_purchase_claim",
                      q["hard_blockers"],q)

    def test_unsupported_sku_and_unverified_prices_are_blocked(self):
        snap=self.snapshot();dec=STRATEGY.decide(snap)
        for txt in (
            "We guarantee AO-9999 for your HDPE pipes. Could you forward?",
            "AO-1010 is only USD 3/kg for your HDPE pipes. Could you forward?",
            "Your company currently buys AO-1010. Could you forward?"):
            ev=QA.evaluate(snap,dec,{"subject":"HDPE additive supply","body":txt})
            self.assertEqual(ev["decision"],"BLOCK",ev)

    def test_no_reply_d7_does_not_require_new_website_fact(self):
        self._sent();self._followup_task()
        snap=self.snapshot();snap["applications"]=[]
        dec=STRATEGY.decide(snap)
        body=("Hello team, just checking whether my earlier note reached the right "
            "colleague. We can share product specifications for your team's review "
            "if relevant. Could you please forward the earlier message to purchasing?")
        q=QA.evaluate(snap,dec,{"subject":"Re: Original message","body":body})
        self.assertNotIn("missing_official_application_personalization",q["reasons"])
        self.assertEqual(q["decision"],"PASS_REVIEW",q)

    def test_linkedin_requires_current_employment(self):
        snap=self.snapshot()
        dec=STRATEGY.decide(snap,channel="linkedin")
        self.assertIn("linkedin_current_employment_not_verified",dec["blockers"])
        self.assertEqual(QA.evaluate(snap,dec,
            {"body":"May I connect about polymer stabilizers for HDPE pipes?"})["decision"],"BLOCK")

    def test_production_schema_not_changed_by_snapshot(self):
        before=self.c.total_changes
        SNAP.build(self.c,"CUS-FAKE","CON-GW",as_of=NOW)
        self.assertEqual(self.c.total_changes,before)

    def test_all_16_synthetic_scenarios_are_auditable(self):
        f=Path(__file__).parent/"fixtures"/"communication_v2_scenarios.json"
        data=json.loads(f.read_text())
        self.assertEqual(len(data["scenarios"]),16)
        self.assertEqual(set(x["case_id"] for x in data["scenarios"]),
                         {"T"+str(i).zfill(2) for i in range(1,17)})
        self.assertTrue(all(x["synthetic"] for x in data["scenarios"]))
        self.assertTrue(all("synthetic" in x["scenario"] or "fictional" in x["scenario"]
                            for x in data["scenarios"]))


if __name__=="__main__":
    unittest.main()
