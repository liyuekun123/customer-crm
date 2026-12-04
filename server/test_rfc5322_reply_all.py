"""Unit tests for RFC 5322 Reply-All recipient builder and multi-To 4193 dispatch safety."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path

os.environ.setdefault("CRM_TEST_MODE", "1")

import email_reply_all_recipients as REPLY_ALL


def _seed_conn(path: Path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE contacts (
            id TEXT PRIMARY KEY,
            customer_id TEXT,
            email TEXT,
            is_do_not_send INTEGER DEFAULT 0,
            verify_result TEXT
        );
        CREATE TABLE events (
            id TEXT PRIMARY KEY,
            bounce_addr TEXT
        );
        """
    )
    conn.commit()
    return conn


class Rfc5322ReplyAllTests(unittest.TestCase):
    def test_reply_all_matches_mailbird_rfc5322_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = _seed_conn(Path(tmp) / "test.db")
            inbound = {
                "from_addr": "coo.door@rflgroupbd.com",
                "to_json": json.dumps(["alex@lanjingchemical.com", "rfl253@rflgroupbd.com"]),
                "cc_json": json.dumps(["coo.door@prangroup.com", "scm26@rflgroupbd.com"]),
            }
            to_addr, cc_addr = REPLY_ALL.reply_all_recipients(
                conn, inbound, self_email="alex@lanjingchemical.com"
            )
            self.assertEqual(to_addr, "coo.door@rflgroupbd.com, rfl253@rflgroupbd.com")
            self.assertEqual(cc_addr, "coo.door@prangroup.com, scm26@rflgroupbd.com")

            # Verify parent matcher allows exact RFC 5322 multi-To and single-To
            self.assertTrue(
                REPLY_ALL.reply_to_addresses_match_parent(
                    inbound, to_addr, self_email="alex@lanjingchemical.com"
                )
            )
            self.assertTrue(
                REPLY_ALL.reply_to_addresses_match_parent(
                    inbound, "coo.door@rflgroupbd.com", self_email="alex@lanjingchemical.com"
                )
            )

            # Fail closed on stranger injection, missing original sender, or internal address
            self.assertFalse(
                REPLY_ALL.reply_to_addresses_match_parent(
                    inbound, "coo.door@rflgroupbd.com, stranger@other.com", self_email="alex@lanjingchemical.com"
                )
            )
            self.assertFalse(
                REPLY_ALL.reply_to_addresses_match_parent(
                    inbound, "rfl253@rflgroupbd.com", self_email="alex@lanjingchemical.com"
                )
            )
            self.assertFalse(
                REPLY_ALL.reply_to_addresses_match_parent(
                    inbound, "coo.door@rflgroupbd.com, alex@lanjingchemical.com", self_email="alex@lanjingchemical.com"
                )
            )

            # Verify contact matching semantics (strict for non-reply, membership for reply)
            self.assertTrue(REPLY_ALL.contact_matches_to_addr("coo.door@rflgroupbd.com", to_addr, is_reply=True))
            self.assertFalse(REPLY_ALL.contact_matches_to_addr("coo.door@rflgroupbd.com", to_addr, is_reply=False))
            self.assertTrue(REPLY_ALL.contact_matches_to_addr("coo.door@rflgroupbd.com", "coo.door@rflgroupbd.com", is_reply=False))

            # Verify physical SMTP MIME header & envelope RCPT TO parsing (exact mailsmtp/worker logic)
            msg = EmailMessage()
            msg["From"] = "alex@lanjingchemical.com"
            msg["To"] = to_addr
            msg["Cc"] = cc_addr
            msg["Subject"] = "Re: UV Absorbers (BP-12, UV-P) & KCB for Banga Building Materials"
            msg.set_content("Test body")
            rcpts = list(dict.fromkeys(
                addr.strip()
                for _, addr in getaddresses(msg.get_all("To", []) + msg.get_all("Cc", []))
                if addr.strip()
            ))
            self.assertEqual(
                rcpts,
                [
                    "coo.door@rflgroupbd.com",
                    "rfl253@rflgroupbd.com",
                    "coo.door@prangroup.com",
                    "scm26@rflgroupbd.com",
                ],
            )
            conn.close()

    def test_excludes_dnc_and_bounced_peers_from_multi_to_and_cc(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = _seed_conn(Path(tmp) / "test.db")
            conn.execute("INSERT INTO contacts VALUES ('CON-1','CUS-1','dnc@buyer.com',1,'通过')")
            conn.execute("INSERT INTO events VALUES ('EVT-1','bounced@buyer.com')")
            conn.commit()
            inbound = {
                "from_addr": "boss@buyer.com",
                "to_json": json.dumps(["alex@lanjingchemical.com", "dnc@buyer.com", "coo@buyer.com"]),
                "cc_json": json.dumps(["bounced@buyer.com", "buyer@buyer.com", "coo@buyer.com"]),
            }
            to_addr, cc_addr = REPLY_ALL.reply_all_recipients(
                conn, inbound, self_email="alex@lanjingchemical.com"
            )
            self.assertEqual(to_addr, "boss@buyer.com, coo@buyer.com")
            self.assertEqual(cc_addr, "buyer@buyer.com")

            # Verify tracking engagement validator allows RFC 5322 multi-To Reply-All
            # while still blocking non-reply multi-To and DNC recipients
            import email_engagement_service as ENG
            conn.execute("INSERT INTO contacts VALUES ('CON-2','CUS-1','boss@buyer.com',0,'通过')")
            conn.execute("INSERT INTO contacts VALUES ('CON-3','CUS-1','coo@buyer.com',0,'通过')")
            conn.commit()
            ENG._valid_primary_external_recipient(conn, {
                "customer_id": "CUS-1",
                "contact_id": "CON-2",
                "reply_to_inbound_id": "INB-1",
                "to_addr": "boss@buyer.com, coo@buyer.com",
            })
            with self.assertRaises(ENG.EngagementError):
                ENG._valid_primary_external_recipient(conn, {
                    "customer_id": "CUS-1",
                    "contact_id": "CON-2",
                    "reply_to_inbound_id": None,
                    "to_addr": "boss@buyer.com, coo@buyer.com",
                })
            with self.assertRaises(ENG.EngagementError):
                ENG._valid_primary_external_recipient(conn, {
                    "customer_id": "CUS-1",
                    "contact_id": "CON-2",
                    "reply_to_inbound_id": "INB-1",
                    "to_addr": "boss@buyer.com, dnc@buyer.com",
                })
            conn.close()


if __name__ == "__main__":
    unittest.main()
