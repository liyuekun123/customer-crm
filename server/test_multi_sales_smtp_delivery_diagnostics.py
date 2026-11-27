"""4193 physical SMTP diagnostics: synthetic exceptions, no network or mail."""
import json
import os
import smtplib
import tempfile
import unittest
from pathlib import Path

import multi_sales_legacy_engine_worker as CHILD
import multi_sales_mailbox_runtime_pool as POOL


class SMTPDiagnosticsTests(unittest.TestCase):
    def test_smtp_response_code_is_recorded_without_server_text(self):
        error=smtplib.SMTPDataError(552,b'private provider response and credential')
        proof=CHILD._smtp_exception_evidence(error)
        self.assertEqual(proof['failure_class'],'smtp_response')
        self.assertEqual(proof['exception_class'],'SMTPDataError')
        self.assertEqual(proof['smtp_response_code'],552)
        with tempfile.TemporaryDirectory() as folder:
            queue=Path(folder)/'isolated_outbox.sqlite3'
            POOL._record_smtp_delivery_diagnostic(queue,'EML-FAKE',{
                'status':'smtp_result_ambiguous',
                'delivery_phase':'after_smtp_boundary',
                **proof},20834149)
            dest=Path(folder)/'smtp_delivery_diagnostics.jsonl'
            self.assertEqual(dest.stat().st_mode & 0o777,0o600)
            raw=dest.read_text(encoding='utf-8')
            record=json.loads(raw)
            self.assertEqual(record['smtp_response_code'],552)
            self.assertEqual(record['phase'],'after_smtp_boundary')
            self.assertEqual(record['mime_bytes'],20834149)
            self.assertFalse(record['safe_to_auto_retry'])
            self.assertNotIn('private provider response',raw)
            self.assertNotIn('credential',raw)

    def test_timeout_and_parent_unknown_are_fail_closed(self):
        proof=CHILD._smtp_exception_evidence(TimeoutError('sensitive SMTP text'))
        self.assertEqual(proof['failure_class'],'timeout')
        self.assertEqual(proof['exception_class'],'TimeoutError')
        self.assertIsNone(proof['smtp_response_code'])
        with tempfile.TemporaryDirectory() as folder:
            queue=Path(folder)/'isolated_outbox.sqlite3'
            POOL._record_smtp_delivery_diagnostic(queue,'EML-FAKE',{
                'status':'parent_transport_unknown',
                'failure_class':'unsafe user-defined text',
                'exception_class':'user-secret'},321)
            record=json.loads((Path(folder)/'smtp_delivery_diagnostics.jsonl')
                              .read_text(encoding='utf-8'))
            self.assertEqual(record['phase'],'transport_unconfirmed')
            self.assertEqual(record['failure_class'],'unknown')
            self.assertEqual(record['exception_class'],'unknown')
            self.assertFalse(record['safe_to_auto_retry'])

    def test_redacted_protocol_trace_survives_child_and_parent(self):
        e=smtplib.SMTPServerDisconnected('private sender and SMTP password')
        e.lanjing_smtp_stage='waiting_final_reply'
        e.lanjing_smtp_last_reply_code=354
        e.lanjing_smtp_elapsed_ms=1523
        e.lanjing_smtp_steps=[
            {'stage':'data_ready_354','elapsed_ms':500,'reply_code':354},
            {'stage':'data_upload_started','elapsed_ms':650},
            {'stage':'waiting_final_reply','elapsed_ms':720},
            {'stage':'private@example.test','elapsed_ms':850}]
        result=CHILD._smtp_exception_evidence(e)
        self.assertEqual(result['smtp_stage'],'waiting_final_reply')
        self.assertEqual(len(result['smtp_stage_trace']),3)
        with tempfile.TemporaryDirectory() as folder:
            POOL._record_smtp_delivery_diagnostic(
                Path(folder)/'synthetic.db','EML-SYNTHETIC',
                {'status':'smtp_result_ambiguous',
                 'delivery_phase':'after_smtp_boundary',**result},1234)
            text=(Path(folder)/'smtp_delivery_diagnostics.jsonl').read_text()
            actual=json.loads(text)
            self.assertEqual(actual['smtp_stage'],'waiting_final_reply')
            self.assertEqual(actual['smtp_elapsed_ms'],1523)
            self.assertEqual(actual['smtp_last_reply_code'],354)
            self.assertEqual(len(actual['smtp_stage_trace']),3)
            self.assertFalse(actual['safe_to_auto_retry'])
            self.assertNotIn('password',text)
            self.assertNotIn('private@example.test',text)

    def test_no_historical_stage_is_not_misrepresented(self):
        proof=CHILD._smtp_exception_evidence(
            smtplib.SMTPServerDisconnected('historic exception without phase'))
        self.assertEqual(proof['smtp_stage'],'stage_unavailable')
        self.assertEqual(proof['smtp_stage_trace'],[])


if __name__=='__main__':
    unittest.main()
