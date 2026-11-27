"""Mail preview stays customer-facing without engineering-only controls."""
from __future__ import annotations

import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / 'web' / 'app.js'
INDEX = Path(__file__).resolve().parents[1] / 'web' / 'index.html'


class CustomerFacingEmailPreviewTests(unittest.TestCase):
    def setUp(self):
        self.js = APP.read_text(encoding='utf-8')

    def test_preview_only_has_close_action_and_readonly_body(self):
        start = self.js.index('async function openEmailPreview(emailId)')
        end = self.js.index('async function showEmployeeContentReview(', start)
        preview = self.js[start:end]
        self.assertIn('id="emailPreviewClose"', preview)
        self.assertIn('id="emailPreviewFrame"', preview)
        self.assertIn('sandbox title="邮件正文预览"', preview)
        self.assertNotIn('emailPreviewTrial', preview)
        self.assertNotIn('逐封审批准备检查', preview)
        self.assertNotIn('原样读取当前 CRM HTML', preview)
        self.assertIn('附件 · ${files.length}', preview)

    def test_engineering_only_actions_not_in_day_to_day_customer_view(self):
        start = self.js.index('function emailDraftsHtml(items)')
        end = self.js.index('function ', start + 20)
        cards = self.js[start:end]
        self.assertNotIn('data-email-dry-run', cards)
        self.assertNotIn('个人邮箱发送模拟检查', cards)
        self.assertNotIn('按 external_id 核对', cards)
        self.assertIn('刷新发送状态', cards)
        self.assertIn('data-email-preview', cards)
        self.assertIn('data-email-cancel', cards)

    def test_security_approval_and_backend_review_unchanged(self):
        self.assertIn('async function showEmployeeContentReview(', self.js)
        self.assertIn('data-approval-approve', self.js)
        self.assertIn('data-approval-schedule', self.js)
        self.assertIn('data-approval-cancel', self.js)
        self.assertIn('data-approval-preview', self.js)
        self.assertIn('/api/email-outbox/${encodeURIComponent(emailId)}/content-review', self.js)
        self.assertIn('src="/app.js?v=',INDEX.read_text(encoding='utf-8'))
        self.assertIn('emailQualityShadowPanel', self.js)
        self.assertIn('/quality-preview',self.js)
        self.assertIn('AI 文案质量建议（V2 · 只读）',self.js)
        self.assertIn('safety_details',self.js)


if __name__ == '__main__':
    unittest.main()
