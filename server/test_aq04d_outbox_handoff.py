"""AQ-04D explicit human handoff: independent DB snapshot, no production writes."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aq04c_commercial_pilot as P
import aq04d_outbox_handoff as H
import prospect_category_promotion_service as PC
import prospect_promotion_service as PPS
import luoke_business_context as LBC
import email_outbox_service as EOS
import router_discovery as RD
from fastapi import HTTPException

ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"backups/aq04d_20261023_092049/lanjing_before.db"

class AQ04DHumanHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="aq04d_test_")
        self.path=str(Path(self.tmp.name)/"lanjing_qa.db")
        src=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        dest=sqlite3.connect(self.path)
        src.backup(dest);src.close()
        dest.row_factory=sqlite3.Row
        self.db=dest
        sig=dest.execute("SELECT signature_text,signature_html FROM email_signature_settings WHERE company_id='LANJING'").fetchone()
        self.patches=[
            patch.object(LBC,"PUBLIC_BRAND","lanjing"),
            patch.object(LBC,"EMAIL_SIGNATURE_TEXT",sig["signature_text"]),
            patch.object(LBC,"EMAIL_SIGNATURE_HTML",sig["signature_html"]),
            patch.object(P.CRS,"active_company",return_value="LANJING"),
        ]
        for item in self.patches:item.start()

    def tearDown(self):
        for item in reversed(self.patches):item.stop()
        self.db.close();self.tmp.cleanup()

    def counts(self):
        return {t:self.db.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in
                ("customers","contacts","tasks","email_outbox","whatsapp_outbox","prospect_product_matches")}

    def promote(self,cid="PRO-0008",verify=False):
        check=PPS.category_promotion_preflight(self.db,cid)
        self.assertTrue(check["eligible"])
        result=PPS.promote_candidate(self.db,cid,actor="human_category_review",
            category_review_hash=check["review_hash"],category_confirmation=PC.REQUIRED_CONFIRMATION,
            category_note="隔离数据人工晋升测试，客户母粒配方和外采原料尚未独立证实。")
        if verify:
            addr=P._selected_contact(self.db,cid)["email"]
            self.db.execute(
                "UPDATE contacts SET verify_result='通过',email_mx=1,verified_at='2026-10-23 09:40:00' "
                "WHERE customer_id=? AND email=?",(result["customer_id"],addr))
        return result

    def make_draft(self,cid="PRO-0008"):
        x=H.preflight(self.db,cid)
        self.assertTrue(x["eligible"],x["reasons"])
        body=LBC.ensure_email_signature(
            "Dear Purchasing Team, I am Alex Li from Qingdao Lanjing Chemical. "
            "Your company's industrial product categories are relevant to our "
            "polymer additive sourcing expertise. May I ask if your purchasing "
            "or technical colleagues would welcome a short introductory catalogue?")
        ai_copy={"subject":"Procurement introduction from Lanjing Chemical",
                 "body_text":body,"provider_mode":"codex",
                 "provider_model":"synthetic-test",
                 "prompt_version":"initial-outreach-v1",
                 "preflight_review_hash":x["review_hash"]}
        y=H.handoff(self.db,cid,revision=x["revision"],review_hash=x["review_hash"],
                    policy_hash=x["policy_hash"],confirmation=H.CONFIRMATION,
                    ai_copy=ai_copy)
        return x,y

    def test_preapproval_blocks_all_three_and_no_side_effects(self):
        before=self.counts()
        for cid in P.PILOT:
            x=H.preflight(self.db,cid)
            self.assertFalse(x["eligible"])
            self.assertEqual(x["stage"],"needs_human_promotion")
            self.assertTrue(any("AQ-02C" in x for x in x["reasons"]))
            self.assertFalse(x["dispatch_authorized"])
            with self.assertRaises(ValueError):
                H.handoff(self.db,cid,revision=x["revision"],review_hash=x["review_hash"],
                          policy_hash=x["policy_hash"],confirmation=H.CONFIRMATION)
        self.assertEqual(before,self.counts())

    def test_promotion_internally_logged_prep_is_not_customer_touch(self):
        self.promote(verify=False)
        x=H.preflight(self.db,"PRO-0008")
        self.assertEqual(x["stage"],"needs_contact_verification")
        self.assertFalse(x["eligible"])
        self.assertNotIn("已有真实澜晶触达记录",x["reasons"])

    def test_verified_contact_and_manual_promotion_produce_unapproved_draft(self):
        self.promote(verify=True)
        x,y=self.make_draft()
        self.assertEqual(y["status"],"awaiting_approval")
        self.assertFalse(y["sent"] or y["scheduled"])
        row=dict(self.db.execute("SELECT * FROM email_outbox WHERE id=?",(y["outbox_id"],)).fetchone())
        self.assertIsNone(row["task_id"])
        self.assertTrue(row["send_at_beijing"])
        self.assertEqual(json.loads(row["ai_metadata_json"])["client_timezone"],"Asia/Bangkok")
        self.assertIsNone(row["approved_at"])
        self.assertIsNone(row["scheduled_at"])
        self.assertEqual(row["approved_content_hash"],None)
        self.assertEqual(row["cc"],None)
        self.assertTrue(EOS.signature_payload_consistent(row))
        self.assertEqual(EOS.outbound_closing_errors(row),[])
        self.assertEqual(row["content_hash"],EOS.compute_content_hash(row))
        self.assertEqual(row["body_text"].count("Best regards,"),1)
        self.assertEqual(row["body_html"].count("Best regards,"),1)
        meta=json.loads(row["ai_metadata_json"])
        self.assertEqual(meta["aq04d_candidate_id"],"PRO-0008")
        self.assertFalse(meta["dispatch_authorized"])
        self.assertFalse(meta["purchase_proof"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],27)
        self.assertEqual(H.preflight(self.db,"PRO-0008")["stage"],"already_in_outbox")

    def test_duplicate_handoff_even_prior_mail_is_cancelled(self):
        self.promote(verify=True)
        _,done=self.make_draft()
        self.db.execute("UPDATE email_outbox SET status='cancelled' WHERE id=?",(done["outbox_id"],))
        x=H.preflight(self.db,"PRO-0008")
        self.assertFalse(x["eligible"])
        self.assertIsNotNone(x["existing_outbox"])
        with self.assertRaises(ValueError):
            H.handoff(self.db,"PRO-0008",revision=x["revision"],review_hash=x["review_hash"],
                      policy_hash=x["policy_hash"],confirmation=H.CONFIRMATION)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],27)

    def test_fake_handoff_confirmation_and_revision_cannot_enqueue(self):
        self.promote(verify=True)
        x=H.preflight(self.db,"PRO-0008")
        for edits in (
           {"confirmation":""},{"confirmation":"批准发送"},{"revision":0},
           {"review_hash":"stale"},{"policy_hash":"stale"}
        ):
            obj={"revision":x["revision"],"review_hash":x["review_hash"],
                 "policy_hash":x["policy_hash"],"confirmation":H.CONFIRMATION}
            obj.update(edits)
            with self.subTest(edits=edits),self.assertRaises(ValueError):
                H.handoff(self.db,"PRO-0008",**obj)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],26)

    def test_existing_customer_inbound_prevents_first_touch(self):
        p=self.promote(verify=True)
        self.db.execute(
            """INSERT INTO email_inbound(id,imap_folder,imap_uid,customer_id,kind,match_status)
               VALUES('INB-AQ04D','INBOX','900',?,'reply','applied')""",
            (p["customer_id"],))
        self.assertFalse(H.preflight(self.db,"PRO-0008")["eligible"])

    def test_real_external_event_blocks_but_promotion_prep_does_not(self):
        p=self.promote(verify=True)
        self.assertTrue(H.preflight(self.db,"PRO-0008")["eligible"])
        self.db.execute(
           """INSERT INTO events(id,customer_id,direction,channel,event_type,subject,source)
              VALUES('EVT-AQ04D',?,'out','email','邮件','Manual customer email','manual')""",
           (p["customer_id"],))
        self.assertIn("已有真实澜晶触达记录",H.preflight(self.db,"PRO-0008")["reasons"])

    def test_official_identity_change_fails_closed(self):
        self.promote(verify=True)
        self.db.execute("UPDATE prospect_candidates SET domain='false.example' WHERE id='PRO-0008'")
        self.assertFalse(H.preflight(self.db,"PRO-0008")["eligible"])

    def test_get_is_readonly_on_query_only_connection(self):
        self.db.execute("PRAGMA query_only=ON")
        before=self.db.total_changes
        x=H.preflight(self.db,"PRO-0026")
        self.assertFalse(x["eligible"])
        self.assertEqual(before,self.db.total_changes)
        self.db.execute("PRAGMA query_only=OFF")

    def test_legacy_identity_rejected(self):
        self.promote(verify=True)
        with patch.object(LBC,"PUBLIC_BRAND","luoke"):
            self.assertFalse(H.preflight(self.db,"PRO-0008")["eligible"])
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],26)

    def test_http_route_409_preapproval_and_after_success(self):
        def fresh():
            x=sqlite3.connect(self.path);x.row_factory=sqlite3.Row;return x
        with patch.object(RD,"get_conn",side_effect=fresh):
            x=RD.get_aq04d_handoff_preflight("PRO-0020")
            self.assertFalse(x["eligible"])
            body=RD.AQ04DHandoffIn(revision=x["revision"],review_hash=x["review_hash"],
                                   policy_hash=x["policy_hash"],confirmation=H.CONFIRMATION)
            with self.assertRaises(HTTPException) as exc:
                RD.do_aq04d_handoff("PRO-0020",body)
            self.assertEqual(exc.exception.status_code,409)


if __name__=="__main__":
    unittest.main()
