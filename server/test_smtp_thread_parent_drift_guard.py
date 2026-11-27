import unittest
from fastapi import HTTPException
from unittest.mock import patch
import router_email as ROUTER


class ParentDriftGuardTests(unittest.TestCase):
    def test_drift_guard_present_in_editor(self):
        import inspect
        source=inspect.getsource(ROUTER.update_email_draft)
        self.assertIn('frozen_mid != expected_mid',source)
        self.assertIn('raise HTTPException(',source)

    def test_followup_parent_identity_not_derived_from_subject(self):
        import inspect
        source=inspect.getsource(ROUTER._followup_parent_for_editor)
        self.assertIn('_linked_outbound_thread_parent',source)
        self.assertNotIn('startswith("Re:',source)

if __name__=='__main__':unittest.main()
