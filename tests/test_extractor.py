import sys
import unittest
import uuid

from bfl_sdk.extractor import extract_incident_payload
from bfl_sdk.sanitize import (
    MAX_EXCEPTION_MESSAGE_LENGTH,
    MAX_EXCEPTION_TYPE_LENGTH,
    MAX_METHOD_LENGTH,
    MAX_ROUTE_LENGTH,
    MAX_STACK_FRAMES,
)


class ExtractorTests(unittest.TestCase):
    def test_extracts_strict_bfl_payload_without_locals_or_source(self):
        secret_local = 'local_var_must_never_appear'

        def failing_helper():
            inner_local = 'another_local_secret'
            raise RuntimeError('Payment gateway unavailable (api_key=sk_test_fake_0000_not_real).')

        try:
            failing_helper()
        except RuntimeError as exc:
            payload = extract_incident_payload(
                exc,
                method='post',
                route='api/orders/<int:pk>/charge/?token=query_secret',
                request_id='550e8400-e29b-41d4-a716-446655440000',
            )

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
        self.assertEqual(payload['request_id'], '550e8400-e29b-41d4-a716-446655440000')
        self.assertEqual(payload['method'], 'POST')
        self.assertEqual(payload['route'], 'api/orders/<int:pk>/charge/')
        self.assertEqual(payload['exception_type'], 'RuntimeError')
        self.assertEqual(
            payload['exception_message'],
            'Payment gateway unavailable (api_key=[REDACTED]).',
        )
        self.assertGreaterEqual(len(payload['stack_trace']), 2)
        for frame in payload['stack_trace']:
            self.assertEqual(set(frame.keys()), {'filename', 'lineno', 'function'})
            self.assertIsInstance(frame['lineno'], int)
        serialized = str(payload)
        self.assertNotIn(secret_local, serialized)
        self.assertNotIn('inner_local_secret', serialized)
        self.assertNotIn('query_secret', serialized)
        self.assertNotIn('sk_test_fake_0000_not_real', serialized)

    def test_generates_uuid_when_missing_or_invalid(self):
        missing = extract_incident_payload(ValueError('oops'))
        parsed_missing = uuid.UUID(missing['request_id'])
        self.assertEqual(parsed_missing.version, 4)

        invalid = extract_incident_payload(ValueError('oops'), request_id='not-a-uuid')
        parsed_invalid = uuid.UUID(invalid['request_id'])
        self.assertEqual(parsed_invalid.version, 4)

    def test_handles_broken_str_and_missing_traceback(self):
        class BrokenStrError(Exception):
            def __str__(self):
                raise RuntimeError('str boom')

        payload = extract_incident_payload(BrokenStrError())
        self.assertEqual(payload['exception_type'], 'BrokenStrError')
        self.assertEqual(payload['exception_message'], '')
        self.assertEqual(payload['stack_trace'], [])

    def test_enforces_field_and_50_frame_limits(self):
        def recurse(depth):
            if depth == 0:
                raise RuntimeError('m' * (MAX_EXCEPTION_MESSAGE_LENGTH + 500))
            return recurse(depth - 1)

        try:
            recurse(70)
        except RuntimeError as exc:
            payload = extract_incident_payload(
                exc,
                method='X' * 40,
                route='r' * 400,
            )

        self.assertEqual(len(payload['method']), MAX_METHOD_LENGTH)
        self.assertEqual(len(payload['route']), MAX_ROUTE_LENGTH)
        self.assertLessEqual(len(payload['exception_type']), MAX_EXCEPTION_TYPE_LENGTH)
        self.assertEqual(len(payload['exception_message']), MAX_EXCEPTION_MESSAGE_LENGTH)
        self.assertEqual(len(payload['stack_trace']), MAX_STACK_FRAMES)
        self.assertEqual(payload['stack_trace'][-1]['function'], 'recurse')

    def test_never_imports_django_or_drf(self):
        self.assertNotIn('django', sys.modules)
        self.assertNotIn('rest_framework', sys.modules)
