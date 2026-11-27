"""Contract-driven 16 synthetic V2 scenarios (no CRM DB or external calls)."""
import json
import unittest
from pathlib import Path
import communication_stage_projector as STAGE
import communication_strategy_policy as STRATEGY
import communication_quality_gate as QA

NOW="2026-11-10T18:00:00+08:00"


def standard():
    return {
      "schema_version":"evidence_snapshot_v1","built_at_bj":NOW,
      "snapshot_hash":"sha256:"+"a"*64,
      "customer_id":"CUS-FAKE","contact_id":"CON-FAKE",
      "owner_user_id":"usr_alex",
      "contact":{"id":"CON-FAKE","email":"sales@fictional.example",
        "normalized_role":"sales_gateway","email_verified":True,
        "employment_current_verified":False,"is_do_not_send":False},
      "applications":[{"value":"HDPE pipes","tier":"OBSERVED_FIRST_PARTY","source_ref_id":"EV-TEST"}],
      "supplier_options":[{"code":"AO-1010","buyer_purchase_confirmed":False},
                          {"code":"AO-168","buyer_purchase_confirmed":False}],
      "timeline":{"last_real_send_id":None,"last_real_send_at_bj":None,
         "first_real_send_at_bj":None,"sent_email_count":0,
         "last_verified_email_reply_at_bj":None,
         "verified_whatsapp_reply_count":0,"sent_email_refs":[],
         "active_mail_drafts":[],"active_whatsapp_drafts":[]},
      "commercial":{"opportunities":[],"samples":[],
         "quotes_verified_for_customer_copy":False},
      "cadence_tasks":[],"restrictions":[],"source_refs":[]}


def sent(s, date="2026-11-01 09:00:00"):
    s["timeline"].update({"last_real_send_id":"EML-SYNTH",
        "last_real_send_at_bj":date,"first_real_send_at_bj":date,
        "sent_email_count":1,
        "sent_email_refs":[{"outbox_id":"EML-SYNTH","sent_at_bj":date,
            "recipient":"sales@fictional.example","message_id":"<synthetic@example.test>"}]})
    return s


def task(s,kind,due):
    notes={"NO_REPLY_D7":"第7天","NO_REPLY_D15":"第15天",
           "NO_REPLY_D30":"第30天","QUIET_REVIEW_D90":"第90天"}
    s["cadence_tasks"]=[{"id":"TSK-SYNTH","status":"open",
        "task_type":"low_frequency_review" if kind=="QUIET_REVIEW_D90" else
            "no_reply_followup","note":notes[kind],"due_date":due}]
    return s


def construct(case):
    s=standard();c=case["case_id"]
    if c=="T02":s["contact"]["normalized_role"]="procurement";s["contact"]["email"]="buyer@fictional.example"
    elif c=="T03":sent(s,"2026-11-04 09:00:00");task(s,"NO_REPLY_D7","2026-11-10 09:00:00")
    elif c=="T04":sent(s,"2026-11-03 09:00:00");task(s,"NO_REPLY_D7","2026-11-11 09:00:00")
    elif c=="T05":
        sent(s,"2026-11-08 09:00:00")
        s["timeline"]["first_real_send_at_bj"]="2026-10-24 09:00:00"
        s["timeline"]["sent_email_count"]=2
        task(s,"NO_REPLY_D15","2026-11-10 09:00:00")
    elif c in ("T06","T08"):
        sent(s);task(s,"NO_REPLY_D7","2026-11-10 09:00:00")
        s["timeline"]["last_verified_email_reply_at_bj"]="2026-11-05 09:00:00"
    elif c=="T07":
        s["commercial"]["opportunities"]=[{"id":"OPP-SYNTH","stage":"rfq",
           "demand_summary":"Buyer request for 28 tons AO-B215 and 12 tons AO-168"}]
    elif c=="T09":
        s["commercial"]["samples"]=[{"id":"SAMPLE-SYNTH","status":"requested",
                                     "shipped_at":None,"delivered_at":None}]
    elif c=="T10":s["restrictions"]=[{"code":"customer_stopped","scope":"hard"}]
    elif c=="T11":
        s["cadence_tasks"]=[{"id":"TSK-ROT","task_type":"lanjing_existing_contact_replacement",
            "status":"open","due_date":"2026-11-09 10:00:00"}]
    elif c=="T12":
        s["contact"]["normalized_role"]="procurement"
        s["timeline"]["manual_note_count"]=1
    elif c=="T13":s["contact"]["normalized_role"]="unconfirmed"
    elif c=="T15":s["provider_receipt_state"]="unsettled"
    elif c=="T14":
        sent(s)
        s["timeline"]["active_mail_drafts"]=[{"id":"EML-ALREADY","status":"awaiting_approval"}]
        s["timeline"]["active_whatsapp_drafts"]=[{"id":"WA-ALREADY","status":"draft"}]
    elif c=="T16":
        sent(s)
        s["timeline"]["active_mail_drafts"]=[{"id":"EML-APPROVED","status":"scheduled"}]
    return s


class Matrix(unittest.TestCase):
    def test_all_16_scenarios_stage_channel_and_safety(self):
        path=Path(__file__).parent/"fixtures"/"communication_v2_scenarios.json"
        cases=json.loads(path.read_text())["scenarios"]
        self.assertEqual(len(cases),16)
        for case in cases:
            with self.subTest(case=case["case_id"]):
                snapshot=construct(case)
                current=STAGE.project(snapshot)
                decision=STRATEGY.decide(snapshot,channel=case["channel"])
                self.assertEqual(current["stage"],case["expected_stage"])
                self.assertEqual(decision["action"],case["expected_action"])
                self.assertEqual(decision["send_permission"],"none")
                self.assertTrue(decision["human_approval_required"])
                if case["case_id"] in ("T03","T04","T14","T16"):
                    self.assertIn("no_external_draft_due",decision["blockers"])
                if case["case_id"]=="T10":
                    self.assertIn("customer_stopped",decision["blockers"])
                if case["case_id"]=="T13":
                    self.assertIn("linkedin_current_employment_not_verified",
                                  decision["blockers"])
                if case["case_id"]=="T12":
                    self.assertIsNone(snapshot["timeline"]["last_real_send_id"])
                if case["case_id"]=="T11":
                    self.assertEqual(decision["thread_policy"],
                                     "new_thread_or_channel_context")
                if case["case_id"]=="T07":
                    res=QA.evaluate(snapshot,decision,{"body":"We offer USD 2.4/kg. Please confirm?"})
                    self.assertEqual(res["decision"],"BLOCK")
                if case["case_id"]=="T09":
                    res=QA.evaluate(snapshot,decision,
                        {"body":"Your sample shipped yesterday. Has it arrived?"})
                    self.assertIn("sample_delivery_claim_without_shipment_evidence",
                                  res["hard_blockers"])
                if case["case_id"]=="T15":
                    self.assertEqual(decision["send_permission"],"none")


if __name__=="__main__":unittest.main()
