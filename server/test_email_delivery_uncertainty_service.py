"""SMTP timeout may be delivery-ambiguous: park safely, never fabricate a send."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import email_delivery_uncertainty_service as EDUS


def evidence():
    row={
        "id":"EML-TEST","status":"failed","smtp_status":"failed",
        "to_addr":"purchasing@buyer.example","sent_at":None,"crm_event_id":None,
        "smtp_message_id":"<frozen@lanjingchemical.com>",
        "error":"Connection unexpectedly closed: The read operation timed out",
        "content_hash":"immutable-hash","ai_metadata_json":"{}",
    }
    job={
        "external_id":"EML-TEST","status":"failed","smtp_status":"failed",
        "to_addr":row["to_addr"],"sent_at":None,
        "smtp_message_id":row["smtp_message_id"],
        "last_attempt_at":"2026-10-22 11:30:00",
        "archive_status":"not_attempted",
    }
    by_id={"ok":True,"status":"history_search","folder":"Sent",
           "total_matches":0}
    by_to=dict(by_id)
    return row,job,by_id,by_to


class AmbiguousDeliveryTests(unittest.TestCase):
    def test_smtp_timeout_without_sent_evidence_is_ambiguous(self):
        self.assertEqual(EDUS.qualifies(*evidence()),[])

    def test_found_sent_record_must_block_parking(self):
        row,job,a,b=evidence()
        a["total_matches"]=1
        self.assertTrue(EDUS.qualifies(row,job,a,b))
        a["total_matches"]=0
        b["total_matches"]=1
        self.assertTrue(EDUS.qualifies(row,job,a,b))

    def test_prior_first_touch_to_same_recipient_does_not_block_closing_failed_followup(self):
        row,job,a,b=evidence()
        # Sent contains an older, correctly delivered first touch for this
        # recipient. It is not the timed-out follow-up's Message-ID.
        b.update(total_matches=1,returned=1,truncated=False,items=[{
            "message_id":"<earlier-first-touch@lanjingchemical.com>",
            "to":[row["to_addr"]],
            "subject":"First-touch supply introduction",
        }])
        self.assertEqual(EDUS.qualifies(row,job,a,b),[])

    def test_recipient_search_with_same_message_id_or_incomplete_headers_is_blocked(self):
        row,job,a,b=evidence()
        b.update(total_matches=1,returned=1,truncated=False,
                 items=[{"message_id":row["smtp_message_id"]}])
        self.assertTrue(EDUS.qualifies(row,job,a,b))
        b["items"]=[{"message_id":""}]
        self.assertTrue(EDUS.qualifies(row,job,a,b))
        b["items"]=[{"message_id":"<older@lanjingchemical.com>"}]
        b["truncated"]=True
        self.assertTrue(EDUS.qualifies(row,job,a,b))
        b["truncated"]=False
        b["total_matches"]=2
        self.assertTrue(EDUS.qualifies(row,job,a,b))
        b["total_matches"]=1
        b["returned"]=1
        a["total_matches"]=1
        self.assertTrue(EDUS.qualifies(row,job,a,b))

    def test_fail_closed_on_lost_broker_or_bad_imap(self):
        row,job,a,b=evidence()
        job["status"]="sent"
        self.assertTrue(EDUS.qualifies(row,job,a,b))
        job["status"]="failed"
        a["ok"]=False
        self.assertTrue(EDUS.qualifies(row,job,a,b))

    def test_other_failures_not_downgraded_as_ambiguous(self):
        row,job,a,b=evidence()
        row["error"]="SMTP 550 recipient rejected"
        self.assertTrue(EDUS.qualifies(row,job,a,b))
        row["error"]="Connection unexpectedly closed: The read operation timed out"
        row["sent_at"]="2026-10-22 11:30:00"
        self.assertTrue(EDUS.qualifies(row,job,a,b))

    def test_park_is_idempotent_and_does_not_mark_sent(self):
        row,job,a,b=evidence()
        b.update(total_matches=1,returned=1,truncated=False,items=[{
            "message_id":"<already-sent-introduction@lanjingchemical.com>",
        }])
        c=sqlite3.connect(":memory:")
        c.row_factory=sqlite3.Row
        self.addCleanup(c.close)
        c.executescript("""
          CREATE TABLE email_outbox(
              id TEXT PRIMARY KEY,status TEXT,smtp_status TEXT,to_addr TEXT,
              sent_at TEXT,crm_event_id TEXT,smtp_message_id TEXT,error TEXT,
              content_hash TEXT,ai_metadata_json TEXT,needs_attention INTEGER,
              approval_status TEXT,approved_content_hash TEXT,approved_by TEXT,
              approved_at TEXT,updated_at TEXT
          );
        """)
        c.execute(
            """INSERT INTO email_outbox
               (id,status,smtp_status,to_addr,sent_at,crm_event_id,smtp_message_id,
                error,content_hash,ai_metadata_json,needs_attention,
                approval_status,approved_content_hash)
               VALUES(?,?,?,?,?,?,?,?,?,?,1,'approved','immutable-hash')""",
            tuple(row[key] for key in (
                "id","status","smtp_status","to_addr","sent_at",
                "crm_event_id","smtp_message_id","error","content_hash",
                "ai_metadata_json"
            ))
        )
        with patch("services.log_change") as audit:
            result=EDUS.park(c,row,job,a,b)
            self.assertTrue(result["changed"])
            self.assertFalse(result["sent"])
            again=EDUS.park(c,row,job,a,b)
            self.assertFalse(again["changed"])
            self.assertEqual(audit.call_count,1)
        stored=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-TEST'").fetchone())
        self.assertEqual(stored["status"],EDUS.STATUS)
        self.assertEqual(stored["needs_attention"],0)
        self.assertIsNone(stored["approved_content_hash"])
        self.assertEqual(stored["approval_status"],"revoked")
        self.assertIsNone(stored["sent_at"])
        self.assertIsNone(stored["crm_event_id"])
        self.assertEqual(stored["smtp_message_id"],row["smtp_message_id"])
        self.assertEqual(stored["error"],row["error"])
        memo=json.loads(stored["ai_metadata_json"])["delivery_uncertainty_review"]
        self.assertTrue(memo["sent_folder_absence_is_not_non_delivery_proof"])
        self.assertTrue(memo["same_external_id_must_never_be_reused"])
        self.assertEqual(memo["sent_imap_search_by_recipient"],1)
        self.assertTrue(memo["recipient_history_has_only_other_message_ids"])


if __name__=="__main__":
    unittest.main()
