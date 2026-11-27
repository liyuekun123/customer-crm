"""M6-61 isolated transport and immutable human-approval checks, fictional only."""
from __future__ import annotations

import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor

import email_outbox_service as EOS
import multi_sales_mailbox as MAIL
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_transport_m661 as TRANSPORT
import multi_sales_mail_hub_preflight_m661 as PREFLIGHT
from test_multi_sales_m660_process_workers import PerAccountProcessTests


class AccountIsolatedTransportTests(unittest.TestCase):
    def setUp(self):
        fixture=PerAccountProcessTests("test_three_real_os_processes_have_distinct_pid_and_queue")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.accounts=fixture.accounts
        self.conn=fixture.conn
        self.db=fixture.db

    def spec(self,index):
        uid,aid,_=self.accounts[index]
        return RUNTIME.spec_for(HUB.inspect_readonly(self.db,uid,aid),self.fx.root)

    def test_three_real_os_workers_mock_imap_smtp_isolated_no_send(self):
        started=self.fx._start_all()
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses=list(pool.map(
                lambda index:self.fx._req(index,action="probe_transport"),
                range(3)))
        self.assertEqual(len({r["process_pid"] for r in responses}),3)
        self.assertEqual({r["process_pid"] for r in responses},
                         {p["pid"] for p in started})
        for index,response in enumerate(responses):
            self.assertTrue(response["ok"])
            self.assertTrue(response["smtp_authenticated"])
            self.assertTrue(response["imap_authenticated"])
            self.assertEqual(response["slot"],self.spec(index).slot)
            self.assertEqual(response["transport"],"mock_only")
            self.assertFalse(response["real_network_used"])
            self.assertEqual(response["smtp_messages_sent"],0)
            self.assertFalse(response["send_enabled"])
            self.assertNotIn("synthetic-secret",str(response))
        self.assertEqual(self.fx._req(0,action="list_preview")["counts"],{})
        self.assertEqual(self.fx._req(1,action="list_preview")["counts"],{})
        self.assertEqual(self.fx._req(2,action="list_preview")["counts"],{})

    def test_wrong_secret_service_or_account_rejected_without_session(self):
        alice=self.spec(0)
        iris=self.spec(1)
        ca=TRANSPORT.synthetic_record(alice)
        ci=TRANSPORT.synthetic_record(iris)
        for bad in (ci,TRANSPORT.CredentialIdentity(
            ca.service,ca.account,ci.secret),
            TRANSPORT.CredentialIdentity(ca.service,ci.account,ca.secret),
            TRANSPORT.CredentialIdentity(ci.service,ca.account,ca.secret)):
            provider=TRANSPORT.FakeCredentialProvider({alice.slot:bad})
            factory=TRANSPORT.FakeConnectionFactory({alice.slot:ca})
            with self.assertRaises(TRANSPORT.TransportIsolationError):
                TRANSPORT.probe(alice,provider,factory)
            self.assertEqual(factory.opens,[])

    def test_mock_connections_are_per_account_and_closed_after_auth(self):
        first=self.spec(0)
        second=self.spec(1)
        records={x.slot:TRANSPORT.synthetic_record(x) for x in (first,second)}
        factory=TRANSPORT.FakeConnectionFactory(records)
        provider=TRANSPORT.FakeCredentialProvider(records)
        for spec in (first,second):
            report=TRANSPORT.probe(spec,provider,factory)
            self.assertEqual(report["account_id"],spec.account_id)
        self.assertEqual(len(factory.opens),4)
        self.assertEqual(len({id(x[2]) for x in factory.opens}),4)
        self.assertTrue(all(conn.closed for _,_,conn in factory.opens))
        self.assertEqual([t for t,_,_ in factory.opens],
                         ["imap","smtp","imap","smtp"])
        self.assertNotEqual(first.keychain_service,second.keychain_service)

    def test_suspended_employee_cannot_probe_existing_child(self):
        self.fx._start_all()
        slot=self.spec(2).slot
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
        self.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            self.fx._req(2,action="probe_transport")
        worker=self.fx.supervisor.workers[slot]
        response=worker.call({"action":"probe_transport"})
        self.assertFalse(response["ok"])
        self.fx.supervisor.stop("usr_new","mail_new")

    def seed_approvals(self):
        hashes={}
        for i,(uid,aid,sender) in enumerate(self.accounts):
            cid=f"CUS-FICT-M661-{i}"
            eid=f"EML-FICT-M661-{i}"
            self.conn.execute("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",
                              (cid,f"Fictional Buyer {i}",uid))
            self.conn.execute("""UPDATE channel_accounts SET enabled=1,
              verification_status='verified' WHERE id=?""",(aid,))
            self.conn.execute("""UPDATE mailbox_transport_profiles SET
              status='ready',transport_key='http://127.0.0.1:4193'
              WHERE mailbox_account_id=?""",(aid,))
            self.conn.execute("""INSERT INTO email_account_signatures (
              account_id,signature_text,signature_html,show_logo,version,
              updated_by_user_id,updated_at) VALUES (?,?,?,?,?,?,?)""",
              (aid,f"Best regards, {sender}",
               f"<div>Best regards, {sender}</div>",0,1,uid,
               "2026-11-01 09:00:00"))
            signature=MAIL.signature_snapshot(self.conn,aid)
            account=dict(self.conn.execute(
                "SELECT * FROM channel_accounts WHERE id=?",(aid,)).fetchone())
            data={
                "id":eid,"customer_id":cid,"mailbox_account_id":aid,
                "sales_owner_user_id":uid,"to_addr":f"buyer{i}@example.test",
                "subject":f"Fictional offer {i}","cc":"",
                "body_text":f"Hello buyer {i}.\nBest regards, {sender}",
                "body_html":f"<div>Hello</div><div>Best regards, {sender}</div>",
                "attachments_json":"[]","references_json":"[]",
                "send_at_beijing":"2026-11-06 09:00:00",
                "status":"approved","approval_status":"approved",
                "approved_by_user_id":uid,
                "approved_at":"2026-11-01 09:00:00",
                "sender_identity_hash":MAIL.sender_snapshot_hash(account),
                "signature_snapshot_hash":signature["snapshot_hash"]}
            digest=EOS.compute_content_hash(data)
            data["content_hash"]=digest
            data["approved_content_hash"]=digest
            keys=list(data)
            self.conn.execute("INSERT INTO email_outbox ("+
                ",".join(keys)+") VALUES ("+
                ",".join("?" for _ in keys)+")",tuple(data.values()))
            hashes[eid]=digest
        self.conn.commit()
        return hashes

    def test_real_os_workers_validate_all_three_frozen_approvals_but_never_send(self):
        hashes=self.seed_approvals()
        self.fx._start_all()
        for i in range(3):
            eid=f"EML-FICT-M661-{i}"
            result=self.fx._req(i,action="approval_preflight",
                    external_id=eid,expected_hash=hashes[eid])
            self.assertTrue(result["ok"],result)
            self.assertTrue(result["approval_hash_verified"])
            self.assertTrue(result["sender_identity_verified"])
            self.assertTrue(result["signature_snapshot_verified"])
            self.assertTrue(result["approval_only"])
            self.assertFalse(result["can_send"])
            self.assertFalse(result["real_network_used"])
        self.assertEqual(self.fx._req(0,action="list_preview")["counts"],{})

    def test_employee_cannot_preflight_other_employee_approved_draft(self):
        hashes=self.seed_approvals()
        self.fx._start_all()
        eid="EML-FICT-M661-1"
        result=self.fx._req(0,action="approval_preflight",
                           external_id=eid,expected_hash=hashes[eid])
        self.assertEqual(result["status"],"forbidden_or_conflict")
        self.assertFalse(result["ok"])

    def test_tampered_body_or_changed_signature_invalidates_approval(self):
        hashes=self.seed_approvals()
        self.fx._start_all()
        eid="EML-FICT-M661-2"
        self.conn.execute("UPDATE email_outbox SET body_text='TAMPERED' WHERE id=?",
                          (eid,))
        self.conn.commit()
        bad=self.fx._req(2,action="approval_preflight",
                         external_id=eid,expected_hash=hashes[eid])
        self.assertFalse(bad["ok"])
        self.conn.execute("""UPDATE email_outbox SET body_text=?
            WHERE id=?""",(
            "Hello buyer 2.\nBest regards, new.employee@example.test",eid))
        self.conn.execute("""UPDATE email_account_signatures SET
            signature_text='Changed after approval' WHERE account_id='mail_new'""")
        self.conn.commit()
        bad2=self.fx._req(2,action="approval_preflight",
                          external_id=eid,expected_hash=hashes[eid])
        self.assertFalse(bad2["ok"])

    def test_revocation_or_disabled_mailbox_invalidates_preflight(self):
        hashes=self.seed_approvals()
        self.fx._start_all()
        eid="EML-FICT-M661-1"
        self.conn.execute("""UPDATE email_outbox SET approval_status='revoked'
          WHERE id=?""",(eid,))
        self.conn.commit()
        self.assertFalse(self.fx._req(1,action="approval_preflight",
            external_id=eid,expected_hash=hashes[eid])["ok"])
        self.conn.execute("""UPDATE email_outbox SET approval_status='approved'
          WHERE id=?""",(eid,))
        self.conn.execute("""UPDATE channel_accounts SET enabled=0
          WHERE id='mail_iris'""")
        self.conn.commit()
        self.assertFalse(self.fx._req(1,action="approval_preflight",
            external_id=eid,expected_hash=hashes[eid])["ok"])

    def test_legacy_port_4192_not_accepted_as_new_4193_transport(self):
        hashes=self.seed_approvals()
        self.conn.execute("""UPDATE mailbox_transport_profiles SET
            transport_key='http://127.0.0.1:4192' WHERE mailbox_account_id='mail_alex_lanjing'""")
        self.conn.commit()
        spec=self.spec(0)
        with self.assertRaises(PREFLIGHT.PreflightError):
            PREFLIGHT.inspect_readonly(self.db,spec,
                "EML-FICT-M661-0",hashes["EML-FICT-M661-0"])

    def test_wrong_approval_hash_fails_and_does_not_change_ledger(self):
        hashes=self.seed_approvals()
        spec=self.spec(0)
        original=self.conn.total_changes
        with self.assertRaises(PREFLIGHT.PreflightError):
            PREFLIGHT.inspect_readonly(self.db,spec,
                "EML-FICT-M661-0","f"*64)
        self.assertEqual(self.conn.total_changes,original)
        self.assertEqual(hashes["EML-FICT-M661-0"],
                         self.conn.execute("SELECT content_hash FROM email_outbox "
                          "WHERE id='EML-FICT-M661-0'").fetchone()[0])


if __name__=="__main__":unittest.main()
