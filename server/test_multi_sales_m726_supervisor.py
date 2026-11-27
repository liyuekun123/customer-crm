"""M726 4193 signed read-only account supervisor with mock OS processes.

The HTTP app is exercised without its production lifespan. Each worker uses
fictional email addresses and disposable SQLite queues; no real mail sent,
no production IMAP, no SMTP, no Keychain, no customer-state modifications.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

import iris_email_bridge as BRIDGE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_supervisor_m726 as SUP
from test_multi_sales_m725_real_worker import IsolatedAccountAuditWorkerTests,ACTORS
from test_multi_sales_m722_unified_imap_shadow import SECRET


class Supervisor4193Tests(unittest.TestCase):
    def setUp(self):
        source=IsolatedAccountAuditWorkerTests(
            "test_mutating_send_enqueue_cancel_or_retry_commands_all_denied")
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.source=source
        self.db=source.db
        self.conn=source.conn
        self.accounts={
            aid:{"actor":uid,"sender":sender,"port":port,
                 "queue":str(source.queue_paths[index])}
            for index,(aid,uid,sender,port) in enumerate(ACTORS)}
        self.env=patch.dict(os.environ,{
            "CRM_TEST_MODE":"1",
            SUP.ENABLED_ENV:"1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.pool=SUP.AuditSupervisor(fixture={
            "database":str(self.db),
            "runtime":str(source.root),
            "accounts":self.accounts,
        })
        self.addCleanup(self.pool.close_all)
        for target,new in (
                ("CRM_DB",self.db),
                ("M726_UNUSED",None)):
            if target=="M726_UNUSED":
                continue
            item=patch.object(BRIDGE,target,new)
            item.start();self.addCleanup(item.stop)
        item=patch.object(SUP,"PRODUCTION_POOL",self.pool)
        item.start();self.addCleanup(item.stop)
        self.client=TestClient(BRIDGE.app)
        self.addCleanup(self.client.close)

    def get(self,index,*,actor=None,headers=None,stamp=None):
        account,uid,_,_=ACTORS[index]
        auth=SUP.signed_headers(
            account,actor or uid,timestamp=stamp,key=SECRET)
        return self.client.get(SUP.target(account),
                               headers={**auth,**(headers or {})})

    def test_http_worker_route_is_signed_owner_scoped_and_no_send(self):
        self.assertIn(
            "/_internal/mailboxes/{account_id}/worker-readiness",
            {r.path for r in BRIDGE.app.routes})
        a=self.get(0)
        b=self.get(1)
        self.assertEqual(a.status_code,200,a.text)
        self.assertEqual(b.status_code,200,b.text)
        ja,jb=a.json(),b.json()
        self.assertNotEqual(ja["worker_pid"],jb["worker_pid"])
        self.assertEqual((ja["current_physical_mail_port"],
                          jb["current_physical_mail_port"]),(4192,4193))
        self.assertEqual(
            (ja["legacy_queue_jobs"],jb["legacy_queue_jobs"]),(0,0))
        self.assertEqual(len(self.pool.workers),2)
        for reply in (a,b):
            data=reply.json()
            self.assertTrue(data["per_account_process_verified"])
            self.assertTrue(data["verified_against_fresh_owner"])
            self.assertEqual(data["scope"],
                             "owner_scoped_isolated_readonly_process")
            self.assertFalse(data["can_send"])
            self.assertFalse(data["credential_loaded"])
            self.assertEqual(data["queue_writes"],0)
            self.assertEqual(data["smtp_calls"],0)
            self.assertEqual(data["imap_calls"],0)
            self.assertEqual(reply.headers["cache-control"],"private, no-store")

    def test_repeated_request_reuses_same_worker_not_duplicate(self):
        before=self.get(0).json()
        after=self.get(0).json()
        self.assertEqual(before["worker_pid"],after["worker_pid"])
        self.assertEqual(len(self.pool.workers),1)
        self.assertFalse(after["physical_services_consolidated"])

    def test_no_worker_is_spawned_when_feature_disabled(self):
        with patch.dict(os.environ,{SUP.ENABLED_ENV:"0"}):
            result=self.get(0)
        self.assertEqual(result.status_code,423)
        self.assertEqual(result.json()["status"],"supervisor_not_commissioned")
        self.assertEqual(self.pool.workers,{})

    def test_unsigned_wrong_actor_expired_or_tampered_denied(self):
        path=SUP.target(ACTORS[0][0])
        self.assertEqual(self.client.get(path).status_code,401)
        self.assertEqual(self.get(0,actor="usr_iris").status_code,401)
        self.assertEqual(
            self.get(0,stamp=int(time.time())-61).status_code,401)
        self.assertEqual(
            self.get(0,headers={"x-lanjing-worker-mac":"x"*64}).status_code,
            401)
        self.assertEqual(
            self.client.post(path,json={"op":"send"}).status_code,405)
        self.assertEqual(self.pool.workers,{})

    def test_m658_hmac_cannot_authorize_supervisor(self):
        aid,uid,_,_=ACTORS[0]
        signed=HUB.signed_headers(aid,uid,key=SECRET)
        self.assertEqual(self.client.get(
            SUP.target(aid),headers=signed).status_code,401)

    def test_one_worker_crash_quarantines_it_never_auto_respawns(self):
        first=self.get(0).json()
        self.get(1)
        old=self.pool.workers[ACTORS[0][0]].proc
        old.kill();old.wait(timeout=3)
        denied=self.get(0)
        self.assertEqual(denied.status_code,503)
        self.assertIn(ACTORS[0][0],self.pool.quarantined)
        self.assertEqual(self.get(0).status_code,503)
        other=self.get(1)
        self.assertEqual(other.status_code,200)
        self.assertNotEqual(other.json()["worker_pid"],first["worker_pid"])
        self.assertEqual(len(self.pool.workers),1)

    def test_operator_reset_requires_synthetic_mode_and_cannot_be_http(self):
        self.get(0)
        actor=ACTORS[0][0]
        self.pool.quarantined.add(actor)
        with self.assertRaises(SUP.SupervisorGuardError):
            self.pool.reset_after_out_of_band_reconciliation(actor)
        self.assertEqual(self.get(0).status_code,503)
        self.pool.reset_after_out_of_band_reconciliation(
            actor,test_only=True)
        self.assertEqual(self.get(0).status_code,200)

    def test_owner_revocation_denies_live_child_next_request(self):
        first=self.get(1)
        self.assertEqual(first.status_code,200)
        child=self.pool.workers["mail_iris"].proc
        self.conn.execute(
            "UPDATE crm_users SET status='suspended' WHERE id='usr_iris'")
        self.conn.commit()
        self.assertEqual(self.get(1).status_code,401)
        self.assertIsNotNone(child.poll())
        self.assertNotIn("mail_iris",self.pool.workers)
        self.assertIn("mail_iris",self.pool.quarantined)
        self.assertEqual(self.get(0).status_code,200)
        # No worker may be used after the owner was suspended, including
        # internal calls bypassing the HTTP authentication wrapper.
        with self.assertRaises((SUP.SupervisorGuardError,
                                HUB.MailHubRegistryError)):
            self.pool.audit("usr_iris","mail_iris")

    def test_mailbox_binding_swap_is_not_silently_reused(self):
        self.assertEqual(self.get(0).status_code,200)
        old=self.pool.workers["mail_alex_lanjing"].proc
        self.conn.execute(
            """UPDATE user_channel_bindings SET user_id='usr_iris'
               WHERE account_id='mail_alex_lanjing'""")
        self.conn.commit()
        self.assertEqual(self.get(0).status_code,401)
        self.assertIsNotNone(old.poll())
        self.assertNotIn("mail_alex_lanjing",self.pool.workers)
        self.assertEqual(self.get(1).status_code,200)

    def test_wrong_actor_cannot_evict_another_live_worker(self):
        before=self.get(0).json()
        actual=self.pool.workers["mail_alex_lanjing"].proc
        self.assertEqual(self.get(0,actor="usr_iris").status_code,401)
        self.assertIsNone(actual.poll())
        after=self.get(0).json()
        self.assertEqual(before["worker_pid"],after["worker_pid"])
        self.assertNotIn("mail_alex_lanjing",self.pool.quarantined)

    def test_idle_reaper_closes_only_stale_without_resending(self):
        a=self.get(0).json()
        b=self.get(1).json()
        self.pool.workers["mail_alex_lanjing"].last_used-=500
        reaped=self.pool.close_idle(idle_seconds=60)
        self.assertEqual(reaped,1)
        self.assertNotIn("mail_alex_lanjing",self.pool.workers)
        self.assertIn("mail_iris",self.pool.workers)
        self.assertEqual(
            self.get(1).json()["worker_pid"],b["worker_pid"])
        again=self.get(0).json()
        self.assertNotEqual(a["worker_pid"],again["worker_pid"])
        self.assertFalse(again["can_send"])

    def test_idle_reaper_detects_crash_sticky_no_respawn(self):
        self.get(0)
        child=self.pool.workers["mail_alex_lanjing"].proc
        child.kill();child.wait(timeout=3)
        self.assertEqual(self.pool.close_idle(idle_seconds=0),1)
        self.assertIn("mail_alex_lanjing",self.pool.quarantined)
        self.assertEqual(self.get(0).status_code,503)
        self.assertNotIn("mail_alex_lanjing",self.pool.workers)

    def test_idle_reaper_rejects_negative_cutoff(self):
        with self.assertRaises(SUP.SupervisorGuardError):
            self.pool.close_idle(idle_seconds=-0.1)

    def test_concurrent_accounts_are_separate_no_cross_pids(self):
        with ThreadPoolExecutor(max_workers=4) as ex:
            future=[ex.submit(self.get,i%2) for i in range(8)]
            statuses=[f.result(timeout=20) for f in future]
        self.assertTrue(all(x.status_code==200 for x in statuses),
                        [x.text for x in statuses])
        alex={x.json()["worker_pid"] for i,x in enumerate(statuses)
              if i%2==0}
        iris={x.json()["worker_pid"] for i,x in enumerate(statuses)
              if i%2==1}
        self.assertEqual(len(alex),1)
        self.assertEqual(len(iris),1)
        self.assertFalse(alex&iris)
        self.assertEqual(len(self.pool.workers),2)

    def test_stale_owner_after_approval_is_failed_closed(self):
        self.get(0)
        self.source._approved_handoff()
        # The supervisor exposes only account snapshot; it cannot accept
        # an email_id in GET to read/schedule an existing approved message.
        aid=ACTORS[0][0]
        signed=SUP.signed_headers(aid,"usr_alex",key=SECRET)
        result=self.client.get(
            SUP.target(aid)+"?email_id=EML-FICT-APPROVED",
            headers=signed)
        self.assertEqual(result.status_code,400)
        self.assertNotIn("EML-FICT-APPROVED",result.text)
        self.assertEqual(result.json()["status"],"invalid_query")

    def test_supervisor_close_reaps_all_children_without_queued_actions(self):
        self.get(0);self.get(1)
        children=[x.proc for x in self.pool.workers.values()]
        self.pool.close_all()
        self.assertEqual(self.pool.workers,{})
        self.assertTrue(all(p.poll() is not None for p in children))
        for queue in self.source.queue_paths:
            with __import__("sqlite3").connect(queue) as c:
                self.assertEqual(c.execute(
                    "SELECT COUNT(*) FROM outbox").fetchone()[0],0)

    def test_production_supervisor_never_accepts_fixture_paths(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(SUP.SupervisorGuardError):
                SUP.AuditSupervisor(fixture={
                    "database":str(self.db),"runtime":str(self.source.root)})


if __name__=="__main__":
    unittest.main()
