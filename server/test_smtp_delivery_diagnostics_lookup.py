"""Read-only incident lookup, isolated runtime data only."""
import json
import tempfile
import unittest
from pathlib import Path

import smtp_delivery_diagnostics_lookup as LOOKUP


class LookupTests(unittest.TestCase):
    def test_read_only_redacted_incident(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)/'synthetic'
            folder.mkdir()
            p=folder/'smtp_delivery_diagnostics.jsonl'
            p.write_text(json.dumps({
                'email_id':'EML-FAKE',
                'time_utc':'2035-01-01T00:00:00+00:00',
                'status':'smtp_result_ambiguous','phase':'after_smtp_boundary',
                'smtp_stage':'waiting_final_reply',
                'smtp_stage_trace':[{'stage':'data_ready_354',
                                     'elapsed_ms':5,'reply_code':354}],
                'exception_class':'SMTPServerDisconnected',
                'failure_class':'transport'})+'\n')
            found=LOOKUP.lookup('EML-FAKE',days=None,root=Path(d))
            self.assertEqual(len(found),1)
            self.assertEqual(found[0]['smtp_stage'],'waiting_final_reply')
            self.assertFalse(found[0]['safe_to_auto_retry'])
            self.assertEqual(p.read_text().count('\n'),1)
            self.assertEqual(LOOKUP.lookup('EML-NOTFOUND',days=None,
                                           root=Path(d)),[])

    def test_invalid_id_is_denied(self):
        with self.assertRaises(ValueError):
            LOOKUP.lookup('../../private',days=None,root=Path('/tmp'))
