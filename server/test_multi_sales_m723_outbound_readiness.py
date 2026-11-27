"""M723 no-send 4193 reconciliation: fake CRM and two independent fake queues.

No real Keychain, SMTP, IMAP, actual queue file or production record is used.
The real Iris Starlette route is exercised without triggering lifespan.
"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

import iris_email_bridge as BRIDGE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_outbound_m723 as AUDIT
from test_multi_sales_m722_unified_imap_shadow import (
    SinglePortShadowTests,SECRET,ACTORS,
)


class OutboundReadinessTests(unittest.TestCase):
    def setUp(self):
        source=SinglePortShadowTests(
            "test_disabled_in_production_never_reads_an_actual_account")
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.source=source
        self.db=source.db
        self.conn=source.conn
        root=self.db.parent
        self.folders=root/"runtime"
        self.folders.mkdir(mode=0o700)
        self.alex=root/"alex_durable.sqlite3"
        self.iris=root/"iris_durable.sqlite3"
        self.physical={
            "alex@lanjingchemical.com":(4192,self.alex),
            "iris@lanjingchemical.com":(4193,self.iris),
        }
        for path in (self.alex,self.iris):
            with sqlite3.connect(path) as c:
                c.execute("""CREATE TABLE outbox(
                    external_id TEXT,status TEXT,
                    smtp_status TEXT,archive_status TEXT)""")
            os.chmod(path,0o600)
        self.conn.commit()
        for target,value in (
            ("CRM_DB",self.db),("BASE",root)):
            m=patch.object(BRIDGE,target,value)
            m.start();self.addCleanup(m.stop)
        m=patch.object(AUDIT,"PHYSICAL_QUEUES",self.physical)
        m.start();self.addCleanup(m.stop)
        self.client=TestClient(BRIDGE.app)
        self.addCleanup(self.client.close)

    def add_physical(self,path,rows):
        with sqlite3.connect(path) as c:
            c.executemany(
                """INSERT INTO outbox(external_id,status,smtp_status,archive_status)
                   VALUES(?,?,?,?)""",rows)

    def get(self,account,actor=None,*,timestamp=None,extra=None):
        actor=actor or ACTORS[account][0]
        headers=AUDIT.signed_headers(
            account,actor,timestamp=timestamp,key=SECRET)
        return self.client.get(AUDIT.target(account),
                               headers={**headers,**(extra or {})})

    def test_4193_exposes_owner_scoped_zero_mail_actions_only(self):
        self.add_physical(self.alex,[
            ("EML-F-1","sent","sent","archived"),
            ("EML-F-2","cancelled",None,None),
            ("EML-F-3","failed","failed","not_attempted")])
        alex=self.get("mail_alex_lanjing")
        iris=self.get("mail_iris")
        self.assertEqual(alex.status_code,200,alex.text)
        self.assertEqual(iris.status_code,200,iris.text)
        a,b=alex.json(),iris.json()
        self.assertEqual(a["physical_queue"]["record_count"],3)
        self.assertEqual(a["physical_queue"]["terminal_status_counts"],
                         {"sent":1,"cancelled":1,"failed":1})
        self.assertEqual(b["physical_queue"]["record_count"],0)
        self.assertEqual(a["existing_physical_port"],4192)
        self.assertEqual(b["existing_physical_port"],4193)
        for report in (a,b):
            self.assertEqual(report["future_account_queue_state"],"absent")
            self.assertFalse(report["can_send"])
            self.assertFalse(report["outbound_authorized"])
            self.assertFalse(report["ready_to_stop_legacy_4192"])
            self.assertFalse(report["credential_values_read"])
            self.assertEqual(report["smtp_attempts"],0)
            self.assertEqual(report["production_queue_writes"],0)
            self.assertEqual(report["formal_crm_writes"],0)
            self.assertEqual(report["scope"],
                             "signed_current_owner_physical_queue_audit")
            self.assertEqual(report["physical_queue"]["duplicate_external_id_count"],0)
        self.assertIn("historical_physical_failures_require_reconciliation",
                      a["migration_blockers"])
        self.assertEqual(self.client.get(AUDIT.target("mail_iris")).status_code,401)
        self.assertEqual(
            self.client.post(AUDIT.target("mail_iris"),json={}).status_code,405)
        self.assertEqual(
            self.client.post(
                "/_internal/mailboxes/mail_iris/email/send",json={}
            ).status_code,404)

    def test_cross_employee_grant_and_hmac_domain_separation(self):
        self.assertEqual(
            self.get("mail_alex_lanjing",actor="usr_iris").status_code,401)
        self.assertEqual(
            self.get("mail_iris",actor="usr_alex").status_code,401)
        token=AUDIT.signed_headers("mail_iris","usr_iris",key=SECRET)
        self.assertEqual(
            self.client.get(AUDIT.target("mail_alex_lanjing"),
                            headers=token).status_code,401)
        # M658 account-status headers must not authenticate M723 queue read.
        old=HUB.signed_headers("mail_iris","usr_iris",key=SECRET)
        self.assertEqual(
            self.client.get(AUDIT.target("mail_iris"),
                            headers=old).status_code,401)
        self.assertEqual(
            self.get("mail_iris",timestamp=int(time.time())-120).status_code,401)
        self.assertEqual(
            self.get("mail_iris",extra={"x-lanjing-audit-mac":"0"*64}).status_code,401)

    def test_only_known_physical_account_endpoint_can_be_audited(self):
        self.conn.execute(
            """UPDATE mailbox_transport_profiles
               SET transport_key='http://127.0.0.1:4193'
               WHERE mailbox_account_id='mail_alex_lanjing'""")
        self.conn.commit()
        self.assertEqual(self.get("mail_alex_lanjing").status_code,401)
        self.assertEqual(self.get("mail_iris").status_code,200)
        self.conn.execute(
            """UPDATE user_channel_bindings SET active=0
               WHERE account_id='mail_iris'""")
        self.conn.commit()
        self.assertEqual(self.get("mail_iris").status_code,401)

    def test_scheduled_unknown_and_duplicate_ids_block_carryover(self):
        self.add_physical(self.alex,[
            ("EML-1","sent","sent","archived"),
            ("EML-1","sent","sent","archived"),
            ("EML-2","scheduled",None,None),
            (None,"delivery_unknown",None,None)])
        status=self.get("mail_alex_lanjing")
        self.assertEqual(status.status_code,200,status.text)
        q=status.json()["physical_queue"]
        self.assertEqual(q["record_count"],4)
        self.assertEqual(q["duplicate_external_id_count"],1)
        self.assertEqual(q["missing_external_id_count"],1)
        self.assertEqual(q["in_flight_count"],2)
        self.assertEqual(q["unknown_status_count"],0)
        self.assertIn("physical_queue_jobs_in_flight",
                      status.json()["migration_blockers"])
        self.assertIn("physical_queue_idempotency_gap",
                      status.json()["migration_blockers"])

    def test_unknown_queue_state_is_migration_blocker(self):
        self.add_physical(self.alex,[("EML-X","invented_state",None,None)])
        result=self.get("mail_alex_lanjing")
        self.assertEqual(result.json()["physical_queue"]["unknown_status_count"],1)
        self.assertIn("unrecognized_physical_job_state",
                      result.json()["migration_blockers"])

    def test_legacy_unbound_crm_sent_and_delivery_unknown_reported_not_sent(self):
        self.conn.execute(
            """INSERT INTO customers(id,name,owner_user_id)
               VALUES('C-M723-A','Fictional Alex Customer','usr_alex')""")
        for eid,status in (
            ("EML-A-1","sent"),("EML-A-2","delivery_unconfirmed")):
            self.conn.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,status,sales_owner_user_id)
                   VALUES(?,'C-M723-A',?,'usr_alex')""",(eid,status))
        self.conn.commit()
        a=self.get("mail_alex_lanjing").json()
        i=self.get("mail_iris").json()
        self.assertEqual(a["crm_outbox"]["legacy_unbound_record_count"],2)
        self.assertEqual(a["crm_outbox"]["legacy_unbound_sent_count"],1)
        self.assertEqual(
            a["crm_outbox"]["legacy_unbound_delivery_unconfirmed_count"],1)
        self.assertEqual(i["crm_outbox"]["legacy_unbound_record_count"],0)
        self.assertIn("formal_crm_delivery_unconfirmed",a["migration_blockers"])
        self.assertNotIn("EML-A-1",str(a))
        self.assertNotIn("Fictional Alex",str(i))

    def test_queue_permissions_and_symlink_are_not_silently_accepted(self):
        os.chmod(self.alex,0o644)
        result=self.get("mail_alex_lanjing").json()
        self.assertFalse(result["physical_queue"]["legacy_file_permissions_private"])
        self.assertIn("legacy_queue_file_permissions_not_private",
                      result["migration_blockers"])
        link=self.db.parent/"unsafe_link.sqlite3"
        link.symlink_to(self.alex)
        self.physical["alex@lanjingchemical.com"]=(4192,link)
        response=self.get("mail_alex_lanjing")
        self.assertEqual(response.status_code,401)
        self.assertNotIn(str(self.alex),response.text)

    def test_complete_audit_is_idempotent_and_does_not_touch_any_sqlite(self):
        self.add_physical(self.alex,[("EML-A","sent","sent","archived")])
        tracked=[self.alex,self.iris,self.db]
        before={p:p.stat().st_mtime_ns for p in tracked}
        changes=self.conn.total_changes
        first=self.get("mail_alex_lanjing")
        second=self.get("mail_alex_lanjing")
        self.assertEqual(first.status_code,200)
        self.assertEqual(first.json(),second.json())
        self.assertEqual(changes,self.conn.total_changes)
        self.assertEqual(before,{p:p.stat().st_mtime_ns for p in tracked})


if __name__=="__main__":
    unittest.main()
