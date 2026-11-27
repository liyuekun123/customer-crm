"""M716 read-only monitor uses wholly fictitious per-account SQLite state."""
import base64
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import multi_sales_signed_inbound_health_m716 as HEALTH
import multi_sales_imap_attestation_m710 as SIGN
import test_multi_sales_inbound_pipeline as BASE


class SignedInboxHealthTests(unittest.TestCase):
    def setUp(self):
        fixture=BASE.AccountInboundPipelineTests(
            "test_new_inquiry_without_thread_goes_to_owner_review")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.conn=fixture.c
        temp=tempfile.TemporaryDirectory(prefix="m716_fake_health_")
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)
        self.marker=self.path/"alex.active"
        self.marker.write_text("m715-alex-4192-signed-v1\n")
        self.pin=self.path/"keys.json"
        self.public={
            "mail_b":base64.b64encode(bytes(range(32))).decode(),
            "mail_c":base64.b64encode(bytes(reversed(range(32)))).decode(),
        }
        self.policy={
            "version":SIGN.VERSION,
            "accounts":self.public.copy(),
            "required_accounts":["mail_b","mail_c"],
        }
        self.pin.write_text(json.dumps(self.policy))
        self.now=dt.datetime(2026,11,4,8,0,0,tzinfo=dt.timezone.utc)
        stamp=(self.now-dt.timedelta(seconds=25)).isoformat(timespec="seconds")
        for account,generation,uid in (("mail_b","gen-b",10),("mail_c","gen-c",15)):
            for stream in ("replies","bounces"):
                self.conn.execute(
                    """INSERT INTO email_account_sync_cursors(
                      account_id,stream,folder,uidvalidity,last_uid)
                      VALUES(?,?,'INBOX',?,?)""",
                    (account,stream,generation,uid),
                )
                self.conn.execute(
                    """INSERT INTO email_account_sync_leases(
                      account_id,stream,folder,lease_expires_at,
                      last_run_at,last_result_json,last_error)
                      VALUES(?,?,'INBOX',0,?,?,NULL)""",
                    (account,stream,stamp,json.dumps({
                        "ok":True,"attestation_verified":True,
                        "attestation_key_id":SIGN.key_id(self.public[account]),
                    })),
                )
                self.conn.execute(
                    """INSERT INTO email_account_sync_runs(
                      id,account_id,stream,folder,worker_id,started_at,
                      finished_at,status,checked,applied,quarantined)
                      VALUES(?,?,?,'INBOX','fake-worker',?,?,'complete',0,0,0)""",
                    (account+"-"+stream,account,stream,stamp,stamp),
                )
        for stream in ("replies","bounces"):
            self.conn.execute(
                """INSERT INTO email_sync_state(
                   scope,folder,uidvalidity,last_uid)
                   VALUES(?,'INBOX','gen-b',10)""",
                (f"{stream}:INBOX:alex@lanjingchemical.com",),
            )
        self.conn.commit()

    def report(self):
        return HEALTH.audit(
            self.conn,accounts={"Alex":"mail_b","Iris":"mail_c"},
            alex_account_id="mail_b",key_file=self.pin,
            activation_marker=self.marker,now=self.now)

    def test_both_signed_streams_and_legacy_cursor_are_consistent(self):
        result=self.report()
        self.assertTrue(result["healthy"],result["findings"])
        self.assertEqual(result["findings"],[])
        self.assertFalse(result["writes_performed"])
        self.assertTrue(result["does_not_prove_a_new_buyer_reply"])
        self.assertEqual(result["account_health"]["Alex"]["streams"]["replies"]["last_uid"],10)
        self.assertEqual(result["account_health"]["Iris"]["streams"]["bounces"]["last_uid"],15)

    def test_revoke_required_signature_detects_downgrade_without_touching_mail(self):
        self.policy["required_accounts"].remove("mail_b")
        self.pin.write_text(json.dumps(self.policy))
        result=self.report()
        self.assertFalse(result["healthy"])
        self.assertIn("Alex_strict_signature_not_required",result["findings"])
        self.assertTrue(result["account_health"]["Iris"]["streams"]["replies"]["healthy"])

    def test_wrong_key_and_expired_worker_heartbeat_detected_per_account(self):
        self.conn.execute(
            """UPDATE email_account_sync_leases SET
               last_result_json=?,last_run_at='2026-11-04T07:00:00+00:00'
               WHERE account_id='mail_b' AND stream='replies'""",
            (json.dumps({"ok":True,"attestation_verified":True,
                         "attestation_key_id":"fake-tampered-key"}),),
        )
        result=self.report()
        self.assertFalse(result["healthy"])
        self.assertIn("Alex_replies_signed_worker_not_recently_healthy",result["findings"])
        self.assertTrue(result["account_health"]["Alex"]["streams"]["bounces"]["healthy"])
        self.assertTrue(result["account_health"]["Iris"]["streams"]["replies"]["healthy"])

    def test_owner_suspended_or_legacy_old_cursor_ahead_is_not_healthy(self):
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_b'")
        self.conn.execute("""UPDATE email_sync_state SET last_uid=100
            WHERE scope='bounces:INBOX:alex@lanjingchemical.com'""")
        result=self.report()
        self.assertFalse(result["healthy"])
        self.assertIn("Alex_mailbox_identity_or_owner_invalid",result["findings"])
        self.assertIn("Alex_bounces_old_new_generation_or_position_conflict",
                      result["findings"])

    def test_marker_missing_never_claims_old_new_safety(self):
        self.marker.unlink()
        result=self.report()
        self.assertFalse(result["healthy"])
        self.assertFalse(result["alex_cutover_marker_valid"])
        self.assertIn("alex_cutover_marker_missing_or_invalid",result["findings"])

    def test_legacy_unassigned_non_target_not_an_actionable_buyer_reply(self):
        self.conn.execute("""INSERT INTO email_account_inbound_review(
             account_id,stream,folder,uidvalidity,uid,reason,evidence_json,
             assigned_user_id)
             VALUES('mail_c','replies','INBOX','gen-c',501,'synthetic',
                    ?,NULL)""",
             (json.dumps({"kind":"bounce","from_addr":"mailer@example.test"}),))
        self.conn.execute("""INSERT INTO email_account_inbound_review(
             account_id,stream,folder,uidvalidity,uid,reason,evidence_json,
             assigned_user_id)
             VALUES('mail_c','replies','INBOX','gen-c',502,'synthetic',
                    ?,NULL)""",
             (json.dumps({"kind":"reply","from_addr":"buyer@example.test"}),))
        result=self.report()
        review=result["account_health"]["Iris"]["review"]
        self.assertEqual(review["pending_total"],2)
        self.assertEqual(review["retained_non_target"],1)
        self.assertEqual(review["pending_actionable"],1)
        self.assertEqual(review["pending_without_assignee"],2)
        self.assertEqual(review["actionable_without_assignee"],1)
        self.assertEqual(result["account_health"]["Alex"]["review"]["pending_total"],0)


if __name__=="__main__":
    unittest.main()
