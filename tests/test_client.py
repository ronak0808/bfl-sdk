import io
import json
import logging
import unittest
import urllib.error
import urllib.request

from bfl_sdk.client import API_KEY_HEADER, BFLClient, _NoRedirectHandler
from bfl_sdk.config import BFLConfig

TEST_URL = 'http://127.0.0.1:8000/api/ingest/incidents/'
TEST_KEY = 'bfl_pk_12345678_' + 'S' * 43


class ClientTests(unittest.TestCase):
    def _active_config(self, **overrides):
        params = {'url': TEST_URL, 'api_key': TEST_KEY, 'timeout': 1.5}
        params.update(overrides)
        return BFLConfig(**params)

    def test_sends_expected_http_request_and_sanitized_json_payload(self):
        captured = {}

        def fake_transport(url, body_bytes, headers, timeout):
            captured['url'] = url
            captured['body'] = body_bytes
            captured['headers'] = headers
            captured['timeout'] = timeout
            return 201

        client = BFLClient(self._active_config(), transport=fake_transport)
        try:
            raise ValueError('Failed with api_key=sk_test_fake_123')
        except ValueError as exc:
            result = client.report(
                exc,
                method='POST',
                route='api/orders/<int:pk>/charge/',
                request_id='550e8400-e29b-41d4-a716-446655440000',
            )

        self.assertTrue(result.sent)
        self.assertEqual(result.status_code, 201)
        self.assertEqual(captured['url'], TEST_URL)
        self.assertEqual(captured['timeout'], 1.5)
        self.assertEqual(captured['headers']['Content-Type'], 'application/json')
        self.assertEqual(captured['headers']['Accept'], 'application/json')
        self.assertEqual(captured['headers'][API_KEY_HEADER], TEST_KEY)

        payload = json.loads(captured['body'].decode('utf-8'))
        self.assertEqual(
            set(payload.keys()),
            {
                'request_id',
                'method',
                'route',
                'exception_type',
                'exception_message',
                'stack_trace',
            },
        )
        self.assertEqual(payload['exception_message'], 'Failed with api_key=[REDACTED]')
        self.assertNotIn(TEST_KEY, captured['body'].decode('utf-8'))

    def test_disabled_and_unconfigured_clients_make_zero_requests(self):
        calls = []

        def fail_if_called(*args):
            calls.append(args)
            return 201

        for cfg in (
            BFLConfig(),
            BFLConfig(url=TEST_URL),
            BFLConfig(api_key=TEST_KEY),
            self._active_config(enabled=False),
        ):
            client = BFLClient(cfg, transport=fail_if_called)
            result = client.report(RuntimeError('boom'), method='GET', route='api/a/')
            self.assertFalse(result.sent)
            self.assertEqual(result.reason, 'disabled')

        self.assertEqual(calls, [])

    def test_handles_timeout_and_connection_errors_without_raising_or_leaking(self):
        def timeout_transport(*args):
            raise TimeoutError(f'timeout carrying {TEST_KEY}')

        with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm:
            timeout_result = BFLClient(
                self._active_config(), transport=timeout_transport
            ).report(RuntimeError('raw_secret_msg'), method='GET', route='api/x/')

        self.assertFalse(timeout_result.sent)
        self.assertEqual(timeout_result.reason, 'timeout')
        log_output = '\n'.join(cm.output)
        self.assertNotIn(TEST_KEY, log_output)
        self.assertNotIn('raw_secret_msg', log_output)

        def conn_error_transport(*args):
            raise urllib.error.URLError(ConnectionRefusedError(f'refused {TEST_KEY}'))

        with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm2:
            conn_result = BFLClient(
                self._active_config(), transport=conn_error_transport
            ).report(RuntimeError('raw_secret_msg'), method='GET', route='api/x/')

        self.assertFalse(conn_result.sent)
        self.assertEqual(conn_result.reason, 'connection_error')
        log_output_2 = '\n'.join(cm2.output)
        self.assertNotIn(TEST_KEY, log_output_2)
        self.assertNotIn('raw_secret_msg', log_output_2)

    def test_handles_http_4xx_5xx_and_redirects_safely(self):
        for status_code, expected_reason in (
            (400, 'http_error'),
            (401, 'http_error'),
            (500, 'http_error'),
            (302, 'redirect_blocked'),
        ):
            def http_error_transport(*args, code=status_code):
                raise urllib.error.HTTPError(
                    TEST_URL,
                    code,
                    f'err {TEST_KEY}',
                    {},
                    io.BytesIO(b''),
                )

            with self.subTest(status_code=status_code):
                with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm:
                    result = BFLClient(
                        self._active_config(), transport=http_error_transport
                    ).report(RuntimeError('raw_msg'), method='POST', route='api/x/')

                self.assertFalse(result.sent)
                self.assertEqual(result.status_code, status_code)
                self.assertEqual(result.reason, expected_reason)
                log_output = '\n'.join(cm.output)
                self.assertNotIn(TEST_KEY, log_output)
                self.assertNotIn('raw_msg', log_output)

    def test_no_redirect_handler_blocks_redirects(self):
        handler = _NoRedirectHandler()
        req = urllib.request.Request(TEST_URL, method='POST')
        self.assertIsNone(
            handler.redirect_request(
                req,
                None,
                302,
                'Found',
                {},
                'https://attacker.example.com/steal',
            )
        )

    def test_prevents_recursive_reporting_and_ingest_route_loops(self):
        calls = []

        client = BFLClient(self._active_config())

        def recursive_transport(*args):
            calls.append(1)
            nested = client.report(RuntimeError('nested'), method='GET', route='api/y/')
            self.assertFalse(nested.sent)
            self.assertEqual(nested.reason, 'recursion_guard')
            return 201

        client._transport = recursive_transport
        outer = client.report(RuntimeError('outer'), method='GET', route='api/x/')
        self.assertTrue(outer.sent)
        self.assertEqual(len(calls), 1)

        # Ingest path itself is skipped to prevent self-reporting loops.
        skipped = client.report(
            RuntimeError('ingest error'),
            method='POST',
            route='api/ingest/incidents/',
        )
        self.assertFalse(skipped.sent)
        self.assertEqual(skipped.reason, 'ingest_route_guard')
        self.assertEqual(len(calls), 1)
