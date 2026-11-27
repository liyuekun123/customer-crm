import unittest
from pathlib import Path

class PolicyV2ShadowUiTest(unittest.TestCase):
    def test_ui_is_explicitly_shadow_and_read_only(self):
        root=Path(__file__).resolve().parents[1]
        app=(root/"server/app.py").read_text()
        web=(root/"web/app.js").read_text()
        css=(root/"web/styles.css").read_text()
        self.assertIn('/api/customers/{cid}/policy-v2-shadow',app)
        self.assertIn('"shadow": True',app)
        self.assertIn('"read_only": True',app)
        self.assertIn("Policy V2 Shadow",web)
        self.assertIn("只读 · 不参与执行",web)
        self.assertIn("不会修改客户状态、待办、跟进节奏或发送计划",web)
        self.assertIn("policy-shadow-grid",css)

if __name__=="__main__": unittest.main()
