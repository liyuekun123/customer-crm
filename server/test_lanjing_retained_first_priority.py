"""Priority order of existing-customer work before low-value research."""
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch
import db
import worker_orchestrator_service as O

class RetainedFirstPriorityTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_path=db.DB_PATH
        db.DB_PATH=os.path.join(self.tmp.name,"crm.sqlite")
        self.addCleanup(lambda:setattr(db,"DB_PATH",self.old_path))
        db.init_db()

    def test_followups_and_existing_sales_before_ordinary_research(self):
        calls=[]
        def fake(name,response):
            def run(*args,**kwargs):
                calls.append(name)
                return response.copy() if isinstance(response,dict) else response
            return run
        replacements=[
            (O.LANJING_REFERRAL_SYNC,"synchronize","sync_reply",{}),
            (O.LANJING_CARD_SYNC,"sync","sync_cards",{"new":0}),
            (O.LANJING_FOLLOWUP,"reconcile","reconcile_followup",{"ok":True}),
            (O.LANJING_FOLLOWUP,"prepare_due_approval","prepare_followup",{"ok":True,"prepared":[]}),
            (O.LANJING_DEVELOPMENT,"activate","activate_warm",{"ok":True}),
            (O.LANJING_DEVELOPMENT,"promote_prepared","promote_warm",{"ok":True}),
            (O.LANJING_OFFICIAL_OUTREACH,"verify_batch","verify_official",{"ok":True}),
            (O.LANJING_OFFICIAL_OUTREACH,"prepare_batch","prepare_official",{"ok":True}),
            (O.LANJING_DEVELOPMENT,"recover_replacement_contacts","replace_contact",{"ok":True}),
            (O.LANJING_EXISTING_REMEDIATION,"run_batch","internal_research",{"ok":True}),
            (O.LANJING_POOL,"run_batch","pool_research",{"ok":True}),
            (O.OTS,"preview","opportunity_preview",{"ok":True}),
            (O.RETAINED_GROWTH,"preview_internal_tasks","growth_preview",{"ok":True}),
            (O.CLS,"preview","lifecycle_preview",{"ok":True}),
        ]
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,{"CRM_LANJING_PROACTIVE_WORKERS_READY":"1"}))
            stack.enter_context(patch.object(O.SCOPE,"active_company",return_value="LANJING"))
            stack.enter_context(patch.object(O.TASK_WORK_SYNC,"BACKGROUND_MODE","shadow"))
            for module,method,name,response in replacements:
                stack.enter_context(patch.object(module,method,fake(name,response)))
            stack.enter_context(patch.object(O,"_provider_isolated",return_value={"ok":True}))
            result=O._step_general_task_worker(2)
        self.assertLess(calls.index("reconcile_followup"),calls.index("internal_research"))
        self.assertLess(calls.index("prepare_followup"),calls.index("pool_research"))
        self.assertLess(calls.index("activate_warm"),calls.index("internal_research"))
        self.assertLess(calls.index("promote_warm"),calls.index("internal_research"))
        self.assertLess(calls.index("verify_official"),calls.index("internal_research"))
        self.assertLess(calls.index("internal_research"),calls.index("pool_research"))
        self.assertTrue(result["ok"])
        self.assertFalse(result["sends_external_message"])
        self.assertFalse(result["approves_external_send"])

if __name__=="__main__":
    unittest.main()
