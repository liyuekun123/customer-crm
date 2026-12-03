"""Single-owner no-reply cadence, migration, source gates, approved safety."""
import datetime
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import cadence_policy_owner_service as OWNER
import customer_cadence_service as CCS
import email_followup_service as EFU
import email_outbox_service as EOS
import lanjing_development_followup_service as LJ


class CadenceOwnerTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="cadence-owner-",suffix=".sqlite3")
        os.close(fd);os.unlink(self.path)
        self.previous=db.DB_PATH;db.DB_PATH=self.path
        self.c=db.get_conn(self.path);db.init_db(self.c)
        self.c.execute(
            """INSERT INTO customers(id,name,status,country,tz,created_at,updated_at)
               VALUES ('CUS-X','Test Lanjing Prospect','已发邮件','印度','Asia/Kolkata',?,?)""",
            ("2026-10-22 09:00","2026-10-22 09:00")
        )
        self.c.execute(
            """INSERT INTO email_outbox
               (id,customer_id,status,approval_status,sent_at,ai_metadata_json,
                created_at,updated_at)
               VALUES ('EML-ORIGINAL','CUS-X','sent','approved',
                       '2026-10-22 11:30:27',?,?,?)""",
            (json.dumps({"workflow":OWNER.LANJING_SENT_WORKFLOW}),
             "2026-10-22 11:30:27","2026-10-22 11:30:27")
        )
        self.c.execute(
            """INSERT INTO tasks(id,customer_id,status,kind,is_send,task_type,
               due_date,processing_state,worker_state,action,note,created_at,updated_at)
               VALUES ('TSK-GEN','CUS-X','open','follow_up',1,'no_reply_followup',
                       '2026-10-27 11:30','idle','pending','generic',?,
                       '2026-10-22 11:40','2026-10-22 11:40')""",
            (OWNER.GENERIC_NOTE+"第3-5天 节点。",)
        )
        self.c.execute(
            """INSERT INTO tasks(id,customer_id,status,kind,is_send,task_type,
               due_date,processing_state,worker_state,action,note,created_at,updated_at)
               VALUES ('TSK-LJ','CUS-X','open','follow_up',0,
                       'lanjing_development_followup',
                       '2026-10-29 11:30','awaiting_sent_followup_review',
                       'pending','Lanjing second',?,
                       '2026-10-22 11:40','2026-10-22 11:40')""",
            ("[first_touch=EML-ORIGINAL;step=2]",)
        )
        self.c.commit()

    def tearDown(self):
        self.c.close();db.DB_PATH=self.previous
        if os.path.exists(self.path):os.unlink(self.path)

    def test_dry_run_then_retire_one_generic_without_deleting_tasks_or_email(self):
        self.assertEqual(OWNER.decision(self.c,"CUS-X")["owner"],"lanjing")
        preview=OWNER.reconcile(self.c,dry_run=True)
        self.assertEqual(preview["overlap_customers"],1)
        self.assertEqual([x["task_id"] for x in preview["retired"]],["TSK-GEN"])
        self.assertEqual(self.c.execute(
            "SELECT status FROM tasks WHERE id='TSK-GEN'").fetchone()[0],"open")
        applied=OWNER.reconcile(self.c,dry_run=False)
        self.assertEqual(len(applied["retired"]),1)
        self.assertEqual(self.c.execute(
            "SELECT status FROM tasks WHERE id='TSK-GEN'").fetchone()[0],"cancelled")
        self.assertEqual(self.c.execute(
            "SELECT status FROM tasks WHERE id='TSK-LJ'").fetchone()[0],"open")
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-ORIGINAL'").fetchone()[0],"sent")
        self.assertEqual(OWNER.reconcile(self.c,dry_run=False)["retired"],[])
        self.assertTrue(OWNER.can_generate(self.c,"CUS-X","lanjing_development_followup"))
        self.assertFalse(OWNER.can_generate(self.c,"CUS-X","no_reply_followup"))
        self.assertEqual(CCS.plan_customer(self.c,"CUS-X")["reason"],"cadence_owned_elsewhere")

    def test_human_approved_generic_commitment_is_protected(self):
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,
                     approved_at,scheduled_at,send_at_beijing,created_at,updated_at)
               VALUES ('EML-COMMITTED','CUS-X','TSK-GEN','scheduled','approved',
                       '2026-10-24 10:00','2026-10-24 10:00',
                       '2026-10-27 11:30','2026-10-24 10:00','2026-10-24 10:00')"""
        )
        report=OWNER.reconcile(self.c,dry_run=False)
        self.assertEqual(OWNER.decision(self.c,"CUS-X")["owner"],"generic")
        self.assertEqual(self.c.execute(
            "SELECT status FROM tasks WHERE id='TSK-GEN'").fetchone()[0],"open")
        self.assertEqual(report["retired"][0]["task_id"],"TSK-LJ")
        self.assertEqual(self.c.execute(
            "SELECT status,send_at_beijing FROM email_outbox WHERE id='EML-COMMITTED'"
        ).fetchone()[:],("scheduled","2026-10-27 11:30"))

    def test_customer_reply_moves_out_of_no_reply_policy(self):
        self.c.execute(
            """INSERT INTO events(id,customer_id,direction,channel,event_type,
               occurred_at_bj,created_at)
               VALUES ('EVT-REPLY','CUS-X','in','email','客户回复',
                       '2026-10-26 12:00','2026-10-26 12:00')"""
        )
        decision=OWNER.decision(self.c,"CUS-X")
        self.assertIsNone(decision["owner"])
        result=OWNER.reconcile(self.c,dry_run=False)
        self.assertEqual(len(result["retired"]),2)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-X' AND status='open' AND task_type IN ('no_reply_followup','lanjing_development_followup')"
        ).fetchone()[0],0)

    def test_active_opportunity_suppresses_cadence(self):
        self.c.execute(
            """INSERT INTO sales_opportunities(id,customer_id,title,stage,created_at,updated_at)
               VALUES ('OPP-X','CUS-X','Active Quote','qualified','2026-10-26 10:00',
                       '2026-10-26 10:00')"""
        )
        d=OWNER.decision(self.c,"CUS-X")
        self.assertIsNone(d["owner"])
        self.assertEqual(d["reason"],"active_commercial_opportunity")

    def test_manually_edited_task_is_preserved_as_visible_exception(self):
        self.c.execute(
            """INSERT INTO change_log(entity,entity_id,field,actor,changed_at)
               VALUES ('tasks','TSK-GEN','due_date','web','2026-10-24 09:00')"""
        )
        x=OWNER.reconcile(self.c,dry_run=False)
        self.assertEqual(x["retired"],[])
        self.assertEqual(x["protected"][0]["reason"],"manually_modified_task")

    def test_provenance_requires_real_sent_outbox(self):
        self.c.execute("UPDATE email_outbox SET status='cancelled',sent_at=NULL WHERE id='EML-ORIGINAL'")
        self.assertEqual(OWNER.source_owner(self.c,"CUS-X")["owner"],"generic")

    def test_cross_engine_second_send_blocks_stale_second_stage_and_retires_unapproved(self):
        self.c.execute(
            "UPDATE email_outbox SET smtp_message_id='<first@test.invalid>' WHERE id='EML-ORIGINAL'"
        )
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,
               sent_at,smtp_message_id,created_at,updated_at)
               VALUES('EML-GENERIC','CUS-X','TSK-GEN','sent','approved',
               '2026-10-26 11:30','<second@test.invalid>',
               '2026-10-26 11:30','2026-10-26 11:30')"""
        )
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,
               send_at_beijing,created_at,updated_at)
               VALUES('EML-STALE','CUS-X','TSK-LJ','awaiting_approval',
               'awaiting_approval','2026-10-29 11:30',
               '2026-10-28 11:00','2026-10-28 11:00')"""
        )
        draft=dict(self.c.execute(
            "SELECT * FROM email_outbox WHERE id='EML-STALE'"
        ).fetchone())
        errors=LJ.stage_validation_errors(self.c,draft)
        self.assertTrue(any("已真实发出 2 封" in x for x in errors))
        preview=LJ.reconcile_cross_engine_consumed_stages(self.c,dry_run=True)
        self.assertEqual(preview['retired'][0]['task_id'],'TSK-LJ')
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-STALE'"
        ).fetchone()[0],'awaiting_approval')
        applied=LJ.reconcile_cross_engine_consumed_stages(self.c,dry_run=False)
        self.assertEqual(applied['retired'][0]['drafts'],['EML-STALE'])
        self.assertEqual(self.c.execute(
            "SELECT status,approval_status FROM email_outbox WHERE id='EML-STALE'"
        ).fetchone()[:],('cancelled','revoked'))
        self.assertEqual(self.c.execute(
            "SELECT status FROM tasks WHERE id='TSK-LJ'"
        ).fetchone()[0],'done')
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-GENERIC'"
        ).fetchone()[0],'sent')
        self.assertEqual(LJ.reconcile_cross_engine_consumed_stages(
            self.c,dry_run=False)['retired'],[])

    def test_cross_engine_stage_guard_blocks_early_third_and_protects_manual_draft(self):
        self.c.execute(
            "UPDATE email_outbox SET smtp_message_id='<first@test.invalid>' WHERE id='EML-ORIGINAL'"
        )
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,
               sent_at,smtp_message_id,created_at,updated_at)
               VALUES('EML-GENERIC','CUS-X','TSK-GEN','sent','approved',
               '2026-10-26 11:30','<second@test.invalid>',
               '2026-10-26 11:30','2026-10-26 11:30')"""
        )
        self.c.execute(
            """UPDATE tasks SET note='[first_touch=EML-ORIGINAL;step=3]'
               WHERE id='TSK-LJ'"""
        )
        task=dict(self.c.execute("SELECT * FROM tasks WHERE id='TSK-LJ'").fetchone())
        due=LJ._stage_expected_due(self.c,task,3)
        self.assertEqual(due,'2026-11-06 11:30')
        early={'task_id':'TSK-LJ','customer_id':'CUS-X',
               'send_at_beijing':'2026-11-03 11:30'}
        correct={'task_id':'TSK-LJ','customer_id':'CUS-X',
                 'send_at_beijing':due}
        self.assertTrue(LJ.stage_validation_errors(self.c,early))
        self.assertEqual(LJ.stage_validation_errors(self.c,correct),[])
        # Test the actual common approval + dispatch entrypoint, not merely
        # a service helper, with the Lanjing brand explicitly activated.
        import luoke_business_context as LBC
        old=LBC.PUBLIC_BRAND
        try:
            LBC.PUBLIC_BRAND='lanjing'
            self.assertTrue(EOS.task_purpose_errors(self.c,early))
            self.assertEqual(EOS.task_purpose_errors(self.c,correct),[])
        finally:
            LBC.PUBLIC_BRAND=old
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,
               send_at_beijing,created_at,updated_at)
               VALUES('EML-HELD','CUS-X','TSK-LJ','awaiting_approval',
               'awaiting_approval','2026-11-03 11:30',
               '2026-11-03 10:00','2026-11-03 10:00')"""
        )
        self.c.execute(
            """INSERT INTO change_log(entity,entity_id,field,actor,changed_at)
               VALUES('email_outbox','EML-HELD','send_at_beijing','web',
               '2026-11-03 11:00')"""
        )
        self.c.execute(
            "UPDATE tasks SET note='[first_touch=EML-ORIGINAL;step=2]' WHERE id='TSK-LJ'"
        )
        # Time-only edits are safe to revoke after an independently confirmed
        # second send; human edits to actual content remain protected.
        result=LJ.reconcile_cross_engine_consumed_stages(self.c,dry_run=False)
        self.assertEqual(result['retired'][0]['task_id'],'TSK-LJ')
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-HELD'"
        ).fetchone()[0],'cancelled')

    def test_cross_engine_reconciliation_creates_third_at_d15_not_old_d12(self):
        self.c.execute(
            "UPDATE email_outbox SET smtp_message_id='<first@test.invalid>' WHERE id='EML-ORIGINAL'"
        )
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,
               sent_at,smtp_message_id,created_at,updated_at)
               VALUES('EML-GENERIC','CUS-X','TSK-GEN','sent','approved',
               '2026-10-26 11:30','<second@test.invalid>',
               '2026-10-26 11:30','2026-10-26 11:30')"""
        )
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,
               send_at_beijing,created_at,updated_at)
               VALUES('EML-STALE','CUS-X','TSK-LJ','awaiting_approval',
               'awaiting_approval','2026-10-29 11:30',
               '2026-10-28 11:00','2026-10-28 11:00')"""
        )
        with patch.object(LJ.FIRST,'_scope'),patch.object(LJ,'_stopped',return_value=False):
            result=LJ.reconcile(self.c)
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-STALE'"
        ).fetchone()[0],'cancelled')
        self.assertEqual(self.c.execute(
            "SELECT status FROM tasks WHERE id='TSK-LJ'"
        ).fetchone()[0],'done')
        self.assertEqual(len(result['created']),1)
        self.assertEqual(result['created'][0]['stage'],3)
        # Cadence v3 (2026-12-03): India is a fast market, tier B -> 6/13/26.
        self.assertEqual(result['created'][0]['due'][:16],'2026-11-04 11:30')
        nxt=self.c.execute(
            "SELECT action,note,status FROM tasks WHERE id=?",
            (result['created'][0]['task_id'],)
        ).fetchone()
        self.assertIn('第三封',nxt['action'])
        self.assertIn('step=3',nxt['note'])
        self.assertIn('[cadence_v3:tier=B;market=IN;o=6,13,26,77;',nxt['note'])
        self.assertEqual(nxt['status'],'open')


if __name__=="__main__":
    unittest.main()
