from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest

from bfl_sdk.client import BFLClient
from bfl_sdk.config import BFLConfig


class ProjectApiTests(unittest.TestCase):
    def _start_server(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(('GET', self.path, dict(self.headers), b''))
                if self.path == '/api/project/incidents/3/':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(
                        json.dumps(
                            {
                                'id': 3,
                                'project': 'demo-app',
                                'method': 'GET',
                                'route': 'api/orders/<int:pk>/unit-average/',
                                'exception_type': 'ZeroDivisionError',
                            }
                        ).encode('utf-8')
                    )
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                body = self.rfile.read(length)
                requests.append(('POST', self.path, dict(self.headers), body))
                self.send_response(201)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"id": 1, "result": "passed"}')

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, requests

    def test_fetch_and_report_verification_use_derived_origin_and_api_key(self):
        server, thread, requests = self._start_server()
        key = 'bfl_pk_11223344_' + 'a' * 43
        try:
            cfg = BFLConfig(
                url=f'http://127.0.0.1:{server.server_port}/api/ingest/incidents/',
                api_key=key,
                timeout=2.0,
            )
            self.assertEqual(
                cfg.derive_project_api_base_url(),
                f'http://127.0.0.1:{server.server_port}',
            )
            client = BFLClient(cfg)

            code, data, err = client.fetch_project_incident(3)
            self.assertEqual(code, 200)
            self.assertEqual(err, '')
            self.assertEqual(data['exception_type'], 'ZeroDivisionError')

            miss_code, miss_data, miss_err = client.fetch_project_incident(999)
            self.assertEqual(miss_code, 404)
            self.assertIsNone(miss_data)
            self.assertEqual(miss_err, 'http_error')

            res = client.report_verification(
                3,
                {
                    'contract_id': 'order-unit-average-zero-div',
                    'test_sha256': 'a' * 64,
                    'phase': 'reproduction',
                    'result': 'passed',
                },
            )
            self.assertTrue(res.sent)
            self.assertEqual(res.status_code, 201)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

        self.assertEqual(requests[0][1], '/api/project/incidents/3/')
        self.assertEqual(requests[2][1], '/api/project/incidents/3/verifications/')
        headers_0 = {k.lower(): v for k, v in requests[0][2].items()}
        headers_2 = {k.lower(): v for k, v in requests[2][2].items()}
        self.assertEqual(headers_0.get('x-bfl-api-key'), key)
        self.assertEqual(headers_2.get('x-bfl-api-key'), key)

    def test_invalid_incident_id_and_oversized_payload_rejected(self):
        cfg = BFLConfig(
            url='http://127.0.0.1:9999/api/ingest/incidents/',
            api_key='bfl_pk_11223344_' + 'b' * 43,
        )
        client = BFLClient(cfg)
        self.assertEqual(client.fetch_project_incident(0)[2], 'invalid_incident_id')
        self.assertEqual(client.fetch_project_incident(True)[2], 'invalid_incident_id')
        self.assertFalse(client.report_verification(3, {'big': 'x' * 9000}).sent)
        self.assertEqual(
            client.report_verification(3, {'big': 'x' * 9000}).reason,
            'payload_too_large',
        )


if __name__ == '__main__':
    unittest.main()
