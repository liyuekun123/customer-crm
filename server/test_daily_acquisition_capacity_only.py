"""Regression: email first-touch is never controlled by retired day goals."""
import json
import unittest
from unittest.mock import patch
import db
import daily_acquisition_service as DAS
import daily_acquisition_controller as DAC
import approval_budget_service as B
import test_account_limit_config as FIX
import test_daily_acquisition_service as BASE

class CapacityOnlyTests(unittest.TestCase):
    setUp=FIX.AccountLimitTests.setUp
    add_email=FIX.AccountLimitTests.add_email
    def task(self,tid,cid):
        now=db.now_str()
        self.conn.execute("""INSERT INTO tasks(id,customer_id,action,kind,status,task_type,processing_state,is_send,requires_approval,created_at,updated_at)
            VALUES(?,?,'fixture','action','open','first_touch','idle',1,1,?,?)""",(tid,cid,now,now))
    def test_iris_full_alex_can_use_last_slot_then_resume_after_release(self):
        for i in range(25):self.add_email(i,'CUS-I','usr_budget_iris')
        for i in range(24):self.add_email(i+100,'CUS-A','usr_alex')
        self.task('TSK-I','CUS-I');self.task('TSK-A1','CUS-A');self.task('TSK-A2','CUS-A');self.task('TSK-N','CUS-N')
        inv={'tasks':['TSK-I','TSK-A1','TSK-A2','TSK-N'],'candidates':[]}
        policy=DAS._normalize_policy({'daily_first_touch_draft_target':3,'max_new_first_touch_email_drafts_per_day':3,'reserve_email_approval_slots':3,'reserve_total_approval_slots':5})
        for key in ('daily_first_touch_draft_target','max_new_first_touch_email_drafts_per_day','reserve_email_approval_slots','reserve_total_approval_slots'):
            self.assertNotIn(key,policy)
        cap=DAS._acquisition_capacity(policy,B.snapshot(self.conn),{'email_drafts_created':200,'whatsapp_drafts_created':0})
        self.assertEqual(cap['usable_slots']['email'],1)
        self.assertIsNone(cap['daily_remaining']['email'])
        self.assertTrue(cap['email_first_touch_allowed'])
        self.assertEqual(DAS.first_touch_capacity_plan(self.conn,first_touch=inv),{'tasks':['TSK-A1'],'candidates':[]})
        self.add_email(124,'CUS-A','usr_alex')
        self.assertEqual(DAS.first_touch_capacity_plan(self.conn,first_touch=inv)['tasks'],[])
        self.conn.execute("UPDATE email_outbox SET review_held_at=? WHERE id='EML-100'",(db.now_str(),))
        self.assertEqual(DAS.first_touch_capacity_plan(self.conn,first_touch=inv)['tasks'],['TSK-A1'])
    def test_over_daily_goal_with_all_other_targets_met_keeps_writing(self):
        policy=DAS._normalize_policy({})
        budget=B.snapshot(self.conn)
        metrics={'email_drafts_created':100,'whatsapp_drafts_created':0,'researched':50}
        capacity=DAS._acquisition_capacity(policy,budget,metrics)
        out=DAS._decision(policy=policy,metrics=metrics,deficits={k:0 for k in ('discovered','researched','qualified','promoted','first_touch_drafts')},inventory={'first_touch_backlog':9,'first_touch_executable_backlog':9,'research_backlog':0},pressure={},budget=budget,capacity=capacity,health={'reasons':[]})
        self.assertEqual(out['next_lane'],'first_touch_draft')
        self.assertEqual(DAC._draft_approval_limits({'policy':{'reserve_email_approval_slots':3}}),{})
    def test_batch_size_not_a_daily_ceiling(self):
        for i in range(10):self.task('TSK-A'+str(i),'CUS-A')
        inv={'tasks':['TSK-A'+str(i) for i in range(10)],'candidates':[]}
        self.assertEqual(len(DAS.first_touch_capacity_plan(self.conn,first_touch=inv,limit=4)['tasks']),4)
        self.assertEqual(len(DAS.first_touch_capacity_plan(self.conn,first_touch=inv)['tasks']),10)

class FrozenLegacyPolicyTests(unittest.TestCase):
    setUp=BASE.DailyAcquisitionServiceTests.setUp
    tearDown=BASE.DailyAcquisitionServiceTests.tearDown
    def test_old_daily_snapshot_cannot_resurrect_retired_caps(self):
        run=DAS.ensure_today_run(self.conn,as_of=self.as_of)['run']
        old={**run['policy'],'daily_first_touch_draft_target':3,'max_new_first_touch_email_drafts_per_day':3,'reserve_email_approval_slots':3,'reserve_total_approval_slots':5}
        self.conn.execute('UPDATE acquisition_daily_runs SET policy_json=?,target_first_touch_drafts=3 WHERE id=?',(json.dumps(old),run['id']))
        snap=DAS.preview(self.conn,as_of=self.as_of)
        self.assertNotIn('daily_first_touch_draft_target',snap['policy'])
        self.assertIsNone(snap['acquisition_capacity']['daily_remaining']['email'])
        self.assertEqual(snap['acquisition_capacity']['usable_slots']['email'],snap['approval_budget']['remaining']['email'])
