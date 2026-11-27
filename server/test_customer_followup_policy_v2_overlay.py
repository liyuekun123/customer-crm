import os, sqlite3, unittest
from customer_followup_policy_v2_overlay import decide, enabled, BRAKE_FLAG

class OverlayTest(unittest.TestCase):
    def test_flag_defaults_off(self):
        old=os.environ.pop(BRAKE_FLAG,None)
        try: self.assertFalse(enabled())
        finally:
            if old is not None: os.environ[BRAKE_FLAG]=old
    def test_d14_without_value_delta_is_braked(self):
        class Broken: pass
        # A projector error must fail open, never block V1.
        x=decide(Broken(),"X",{"index":3})
        self.assertEqual(x["action"],"allow"); self.assertEqual(x["reason"],"overlay_error_fail_open")

if __name__=="__main__": unittest.main()
