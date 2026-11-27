"""Regression: owner deleted AI creation-provenance approval restriction.

Source labels remain read-only audit metadata. Human approval and ordinary
content/recipient/delivery safety rules still apply independently.
"""
import os
import tempfile
import unittest
from unittest.mock import patch
import json

import db
import email_outbox_service as EOS
import router_email as ROUTER


class MandatoryAIOriginTest(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="no-ai-source-gate-",suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.conn.execute("""INSERT INTO customers(
            id,name,status,created_at,updated_at)
            VALUES('CUS-TEST','Synthetic Buyer','待开发','now','now')""")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):os.unlink(self.path)

    def test_legacy_provider_and_manual_edits_have_no_origin_approval_gate(self):
        for provider in (
            None,"","fake","reviewable_legacy_evidence_template",
            "verified_official_evidence_template",
            "verified_retained_contact_template","codex","http",
        ):
            with self.subTest(provider=provider):
                sample={"id":"EML-TEST","customer_id":"CUS-TEST",
                        "to_addr":"buyer@synthetic.example",
                        "subject":"Polymer additive supplier introduction",
                        "body_text":"Human edited this message.",
                        "ai_provider":provider,"ai_metadata_json":"{}"}
                with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"),\
                     patch.object(ROUTER.LBC,"PUBLIC_BRAND","lanjing"):
                    self.assertEqual(EOS.mandatory_ai_source_errors(
                        sample,self.conn),[])
                    self.assertEqual(EOS.mandatory_ai_source_errors(
                        sample,None),[])
                    self.assertFalse(ROUTER._decode_approval_row(
                        sample,self.conn)["ai_origin_blocked"])

    def test_origin_audit_still_classifies_real_manual_creator_without_blocking_others(self):
        meta=json.dumps({"manual_recipient_authorization":{
            "source":"crm_user_editor","addresses":["user@synthetic.example"]}})
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,to_addr,status,approval_status,
            subject,body_text,ai_metadata_json,created_at,updated_at)
            VALUES('EML-TEST','CUS-TEST','user@synthetic.example',
                   'awaiting_approval','awaiting_approval',
                   'Supply of additives','Human-authored note',?,
                   '2026-11-11 13:00:00','2026-11-11 13:00:00')""",(meta,))
        self.conn.execute("""INSERT INTO change_log(
            entity,entity_id,field,old_value,new_value,actor,changed_at)
            VALUES('email_outbox','EML-TEST','created',NULL,
                   'awaiting_approval','web','2026-11-11 13:00:00')""")
        self.conn.commit()
        row=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-TEST'").fetchone())
        self.assertTrue(EOS._verified_user_editor_origin(self.conn,row))
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            self.assertEqual(EOS.mandatory_ai_source_errors(row,self.conn),[])
        self.conn.execute("UPDATE change_log SET actor='worker' WHERE entity_id='EML-TEST'")
        self.conn.commit()
        self.assertFalse(EOS._verified_user_editor_origin(self.conn,row))
        # Classification changes, but the human owner can STILL approve
        # a reviewable draft without inventing an AI or editor provenance.
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            self.assertEqual(EOS.mandatory_ai_source_errors(row,self.conn),[])

    def test_no_provenance_gate_for_unattributed_real_inbound_reply(self):
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,to_addr,status,approval_status,
            subject,body_text,created_at,updated_at)
            VALUES('EML-REPLY','CUS-TEST','buyer@synthetic.example',
                'awaiting_approval','awaiting_approval',
                'Re: supply','Human-edited reply','now','now')""")
        self.conn.commit()
        row=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-REPLY'").fetchone())
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            self.assertEqual(EOS.mandatory_ai_source_errors(row,self.conn),[])
        # A fabricated reply thread is still checked separately by the
        # existing thread/parent identity and original-message guards.
        self.assertFalse(EOS.approval_valid(row))

    def test_exact_grade_evidence_check_remains_separate(self):
        row={"id":"EML-MODEL","customer_id":"CUS-TEST",
             "ai_provider":"codex",
             "ai_metadata_json":json.dumps({
                 "trial_inquiry_only":True,
                 "grounded_copy_evidence":{"seller_offer_candidates":[]}}),
             "subject":"UV-99999 for PVC",
             "body_text":"We supply UV-99999."}
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            self.assertTrue(EOS.mandatory_ai_source_errors(row,self.conn))

    def test_old_luoke_archive_remains_unrestricted(self):
        with patch.object(EOS.LBC,"PUBLIC_BRAND","luoke"):
            self.assertEqual(EOS.mandatory_ai_source_errors(
                {"ai_provider":"old_template"},self.conn),[])


if __name__=="__main__":
    unittest.main()
