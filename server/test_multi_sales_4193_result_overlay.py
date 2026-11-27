"""Synthetic signed-receipt projections. No physical queue, SMTP or DB writes."""
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
import multi_sales_4193_result_overlay as OVERLAY

BJ=ZoneInfo("Asia/Shanghai")


class OverlayTests(unittest.TestCase):
    def row(self,**kwargs):
        return dict(id="EML-FAKE",status="scheduled",sales_owner_user_id="usr_alex",
                    mailbox_account_id="mail_fake",transport_job_account_id="mail_fake",
                    email_mcp_msgid="<dummy@fictional.example>",
                    approved_content_hash="abc",content_hash="abc",
                    send_at_beijing="2026-11-09 11:00",cancel_available=True,
                    **kwargs)
    def receipt(self,_,owner,eid):
        self.assertEqual((owner,eid),("usr_alex","EML-FAKE"))
        return dict(ok=True,found=True,email_id=eid,job=dict(
            external_id=eid,request_hash="abc",status="delivery_unconfirmed",
            send_at_beijing="2026-11-09 11:00:00",smtp_status="delivery_unknown"))
    def test_unconfirmed_is_visible_not_cancellable_or_sent(self):
        item=self.row()
        changed=OVERLAY.annotate(None,[item],"usr_alex",
            now=datetime(2026,11,9,11,15,tzinfo=BJ),reader=self.receipt)
        self.assertEqual(changed,1)
        self.assertTrue(item["remote_delivery_unconfirmed"])
        self.assertFalse(item["cancel_available"])
        self.assertEqual(item["status"],"scheduled")
        self.assertTrue(item["needs_attention_display"])
    def test_future_job_never_queries_remote(self):
        item=self.row()
        n=OVERLAY.annotate(None,[item],"usr_alex",
            now=datetime(2026,11,9,10,59,tzinfo=BJ),
            reader=lambda *a: self.fail("unexpected receipt read"))
        self.assertEqual(n,0)
    def test_cross_account_hash_or_failed_read_is_fail_closed(self):
        for field,value in (("sales_owner_user_id","usr_iris"),
                            ("approved_content_hash","tampered"),
                            ("mailbox_account_id","wrong")):
            item=self.row()
            item[field]=value
            changed=OVERLAY.annotate(None,[item],"usr_alex",
                now=datetime(2026,11,9,11,15,tzinfo=BJ),
                reader=lambda *a:self.fail("cross-account read forbidden"))
            self.assertEqual(changed,0)
            self.assertNotIn("remote_delivery_unconfirmed",item)
        item=self.row()
        n=OVERLAY.annotate(None,[item],"usr_alex",
            now=datetime(2026,11,9,11,15,tzinfo=BJ),
            reader=lambda *a:(_ for _ in ()).throw(OSError("offline")))
        self.assertEqual(n,0)
        self.assertNotIn("remote_delivery_unconfirmed",item)
    def test_unproven_receipt_cannot_override_crm(self):
        item=self.row()
        def mismatch(_,owner,eid):
            result=self.receipt(_,owner,eid)
            result["job"]["request_hash"]="changed"
            return result
        self.assertEqual(OVERLAY.annotate(None,[item],"usr_alex",
            now=datetime(2026,11,9,11,15,tzinfo=BJ),reader=mismatch),0)


if __name__=="__main__":
    unittest.main()
