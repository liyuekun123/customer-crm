"""Manual draft MX verification; all tests use synthetic customers and fake DNS."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from fastapi import HTTPException

import db
import email_outbox_service as EOS
import manual_email_recipient_preflight as CHECK
import router_email as ROUTER


def mx_good(email,check_mx=True):
    assert check_mx
    return {"email":email,"syntax_ok":True,"result":"通过","mx_status":"ok",
            "mx_records":["mx.example.invalid"],"note":"MX 可达"}


def mx_bad(email,check_mx=True):
    return {"email":email,"syntax_ok":True,"result":"无MX","mx_status":"none",
            "mx_records":[],"note":"该域名无 MX"}


def mx_temporary(email,check_mx=True):
    return {"email":email,"syntax_ok":True,"result":"待核验","mx_status":"error",
            "mx_records":[],"note":"DNS 临时超时"}


class ManualPreflightTest(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="synthetic-manual-mail-",suffix=".sqlite3")
        os.close(fd);os.unlink(self.path)
        self.conn=db.get_conn(self.path);db.init_db(self.conn)
        self.conn.execute("""INSERT INTO customers(
            id,name,status,owner_user_id,created_at,updated_at)
            VALUES('CUS-FAKE','Fake Polymer Buyer','待开发','usr_alex','now','now')""")
        self.meta=json.dumps({"manual_recipient_authorization":{
            "source":"crm_user_editor","addresses":["person@synthetic-polymer.invalid"],
            "at":"2026-11-01 20:44:45"}})
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,to_addr,subject,body_text,ai_metadata_json,
            status,approval_status,created_at,updated_at)
            VALUES('EML-FAKE','CUS-FAKE','person@synthetic-polymer.invalid',
            'Synthetic purpose','This is test-only copy',?,
            'awaiting_approval','awaiting_approval',
            '2026-11-01 20:44:45','2026-11-01 20:44:45')""",(self.meta,))
        self.conn.execute("""INSERT INTO change_log(
            entity,entity_id,field,old_value,new_value,actor,changed_at)
            VALUES('email_outbox','EML-FAKE','created',NULL,
            'awaiting_approval','web','2026-11-01 20:44:45')""")
        self.conn.commit()
        self.brand=patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing")
        self.brand.start()

    def tearDown(self):
        self.brand.stop()
        self.conn.close()
        if os.path.exists(self.path):os.unlink(self.path)

    def row(self):
        return dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone())

    def test_mx_positive_cached_on_same_envelope_and_no_smtp(self):
        row=self.row()
        with patch.object(CHECK.EC,"check",side_effect=mx_good) as checker:
            result=CHECK.evaluate(self.conn,row)
            self.assertEqual(result["status"],"ok")
            self.assertIn("不能证明",result["meaning"])
            CHECK.save(self.conn,row,result);self.conn.commit()
            self.assertEqual(CHECK.cached(self.row())["status"],"ok")
            proof,errors=CHECK.before_approve(self.conn,self.row())
            self.assertEqual(errors,[])
            self.assertEqual(proof["status"],"ok")
            self.assertEqual(CHECK.before_send(self.conn,self.row()),[])
            checker.assert_called_once()
        # Meta update cannot change the owner's pre-approved content hash.
        self.assertEqual(self.row()["content_hash"],row["content_hash"])

    def test_known_bad_mx_blocks_approval_and_dispatch(self):
        with patch.object(CHECK.EC,"check",side_effect=mx_bad):
            report,errors=CHECK.before_approve(self.conn,self.row())
            self.assertEqual(report["status"],"blocked")
            self.assertTrue(any("无 MX" in error for error in errors))
            self.conn.commit()
            self.assertTrue(CHECK.before_send(self.conn,self.row()))
        self.assertEqual(self.row()["status"],"awaiting_approval")

    def test_transient_dns_error_is_warning_not_immutable_do_not_send(self):
        with patch.object(CHECK.EC,"check",side_effect=mx_temporary):
            report,errors=CHECK.before_approve(self.conn,self.row())
            self.assertEqual(report["status"],"warning")
            self.assertEqual(errors,[])
            self.assertEqual(CHECK.before_send(self.conn,self.row()),[])

    def test_address_edit_invalidates_previous_mx_verification(self):
        report=CHECK.evaluate(self.conn,self.row(),checker=mx_good)
        CHECK.save(self.conn,self.row(),report);self.conn.commit()
        self.conn.execute("UPDATE email_outbox SET to_addr='other@synthetic-polymer.invalid'")
        self.conn.commit()
        self.assertIsNone(CHECK.cached(self.row()))
        with patch.object(CHECK.EC,"check",side_effect=mx_bad):
            self.assertTrue(CHECK.before_send(self.conn,self.row()))

    def test_real_suppression_overrides_good_mx(self):
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,verify_result,is_do_not_send)
            VALUES('CON-FAKE','CUS-FAKE','person@synthetic-polymer.invalid',
            '退信',1)""")
        self.conn.commit()
        report=CHECK.evaluate(self.conn,self.row(),checker=mx_good)
        self.assertEqual(report["status"],"blocked")
        self.assertIn("禁止联系",report["results"][0]["reason"])

    def test_template_can_never_use_manual_preflight_as_ai_bypass(self):
        self.conn.execute("UPDATE change_log SET actor='worker' WHERE entity_id='EML-FAKE'")
        self.conn.commit()
        with patch.object(CHECK.EC,"check",side_effect=mx_good) as checker:
            report,errors=CHECK.before_approve(self.conn,self.row())
            self.assertIsNone(report)
            self.assertEqual(errors,[])
            self.assertFalse(CHECK.is_manual(self.conn,self.row()))
            checker.assert_not_called()
            # Source provenance no longer blocks human review. The forged
            # manual-recipient classification still cannot suppress real MX
            # checking: review uses the ordinary contact/sender gates.
            self.assertEqual(EOS.mandatory_ai_source_errors(self.row(),self.conn),[])

    def test_endpoint_checks_only_existing_manually_created_pending_draft(self):
        with patch.object(ROUTER,"get_conn",return_value=self.conn),\
             patch.object(CHECK.EC,"check",side_effect=mx_good):
            result=ROUTER.verify_manual_email_recipients(
                "EML-FAKE",SimpleNamespace(state=SimpleNamespace(crm_user_id=None)))
            self.assertEqual(result["report"]["status"],"ok")
        # The endpoint owns its DB connection and closes it, inspect a new one.
        with db.get_conn(self.path) as saved:
            row=dict(saved.execute("SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone())
            self.assertEqual(CHECK.cached(row)["status"],"ok")
            self.assertEqual(row["status"],"awaiting_approval")

    def test_other_employee_cannot_verify_legacy_alex_draft(self):
        with patch.object(ROUTER,"get_conn",return_value=self.conn),\
             patch.object(CHECK.EC,"check",side_effect=mx_good) as checker:
            with self.assertRaises(HTTPException) as ctx:
                ROUTER.verify_manual_email_recipients(
                    "EML-FAKE",SimpleNamespace(
                        state=SimpleNamespace(crm_user_id="usr_iris")))
            self.assertEqual(ctx.exception.status_code,403)
            checker.assert_not_called()


if __name__=="__main__":
    unittest.main()
