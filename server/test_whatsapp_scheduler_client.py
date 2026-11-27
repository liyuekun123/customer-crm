import io
import json
import unittest
import urllib.error
from unittest.mock import patch

import whatsapp_scheduler_client as WSC


class WhatsAppSchedulerClientTests(unittest.TestCase):
    def _http_error(self, code, body, content_type='application/json'):
        headers = {'Content-Type': content_type}
        return urllib.error.HTTPError(
            WSC.BASE_URL + '/v1/tasks/x/retry', code, 'error', headers,
            io.BytesIO(body.encode('utf-8')),
        )

    def test_http_json_error_surfaces_bridge_reason_and_status(self):
        error = self._http_error(400, json.dumps({
            'error': 'database is locked', 'code': 'bridge_internal_error'
        }))
        with patch.object(WSC, '_urlopen', side_effect=error):
            with self.assertRaises(WSC.WhatsAppSchedulerError) as ctx:
                WSC.retry_task(bridge_task_id='x', request_hash='h', scheduled_at_ms=123)
        text = str(ctx.exception)
        self.assertIn('database is locked', text)
        self.assertIn('bridge_internal_error', text)
        self.assertIn('HTTP 400', text)

    def test_http_plain_text_error_is_not_lost(self):
        error = self._http_error(502, 'upstream bridge failure', 'text/plain')
        with patch.object(WSC, '_urlopen', side_effect=error):
            with self.assertRaises(WSC.WhatsAppSchedulerError) as ctx:
                WSC.retry_task(bridge_task_id='x', request_hash='h', scheduled_at_ms=123)
        self.assertIn('upstream bridge failure', str(ctx.exception))
        self.assertIn('HTTP 502', str(ctx.exception))

    def test_local_bridge_bypasses_proxy_environment(self):
        response = io.BytesIO(b'{"ok": true}')
        class Opener:
            def __init__(self): self.calls = []
            def open(self, req, timeout=5):
                self.calls.append((req.full_url, timeout))
                return response
        opener = Opener()
        with patch('urllib.request.build_opener', return_value=opener) as build:
            result = WSC.health()
        self.assertTrue(result['ok'])
        self.assertEqual(opener.calls[0][0], WSC.BASE_URL + '/health')
        handler = build.call_args.args[0]
        self.assertIsInstance(handler, urllib.request.ProxyHandler)
        self.assertEqual(handler.proxies, {})


if __name__ == '__main__':
    unittest.main()
