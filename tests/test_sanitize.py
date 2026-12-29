import json
import unittest

from bfl_sdk.sanitize import (
    MAX_EXCEPTION_MESSAGE_LENGTH,
    MAX_FRAME_FILENAME_LENGTH,
    MAX_FRAME_FUNCTION_LENGTH,
    MAX_PAYLOAD_BYTES,
    MAX_STACK_FRAMES,
    MAX_STACK_TRACE_CHARS,
    enforce_stack_trace_limits,
    format_frame,
    sanitize_frame,
    sanitize_text,
    serialize_bounded_payload,
)


class SanitizeTests(unittest.TestCase):
    def test_redacts_common_credentials_and_preserves_punctuation(self):
        cases = [
            (
                'Payment gateway unavailable (api_key=sk_test_fake_0000_not_real).',
                'Payment gateway unavailable (api_key=[REDACTED]).',
            ),
            (
                'Auth failed with token=tok_secret_123, retrying',
                'Auth failed with token=[REDACTED], retrying',
            ),
            (
                'Login error password="super secret value"',
                'Login error password="[REDACTED]"',
            ),
            (
                'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig',
                'Authorization: Bearer [REDACTED]',
            ),
            (
                'Bad header Bearer standalone_token_abc)',
                'Bad header Bearer [REDACTED])',
            ),
            (
                'Connect failed postgresql://app:s3cr3t@db.internal:5432/prod',
                'Connect failed postgresql://[REDACTED]@db.internal:5432/prod',
            ),
            (
                'Webhook failed https://secret_user_token@api.example.com/hook.',
                'Webhook failed https://[REDACTED]@api.example.com/hook.',
            ),
            (
                'Proxy failed https://:only_password_123@proxy.example.com:8443/path)',
                'Proxy failed https://[REDACTED]@proxy.example.com:8443/path)',
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(sanitize_text(raw), expected)

    def test_truncates_after_redaction(self):
        raw = 'x' * (MAX_EXCEPTION_MESSAGE_LENGTH - 5) + ' api_key=real_secret_value'
        result = sanitize_text(raw, max_length=MAX_EXCEPTION_MESSAGE_LENGTH)
        self.assertEqual(len(result), MAX_EXCEPTION_MESSAGE_LENGTH)
        self.assertNotIn('real_secret_value', result)

    def test_sanitize_frame_enforces_limits_and_redacts(self):
        frame = sanitize_frame(
            'a' * (MAX_FRAME_FILENAME_LENGTH + 50),
            0,
            'fn_' + 'b' * (MAX_FRAME_FUNCTION_LENGTH + 50),
        )
        self.assertEqual(set(frame.keys()), {'filename', 'lineno', 'function'})
        self.assertEqual(len(frame['filename']), MAX_FRAME_FILENAME_LENGTH)
        self.assertEqual(frame['lineno'], 1)
        self.assertEqual(len(frame['function']), MAX_FRAME_FUNCTION_LENGTH)

        bool_line = sanitize_frame('app.py?token=secret123', True, 'call_api_key=abc')
        self.assertEqual(bool_line['lineno'], 1)
        self.assertNotIn('secret123', bool_line['filename'])
        self.assertNotIn('abc', bool_line['function'])
        self.assertIn('[REDACTED]', bool_line['filename'])
        self.assertIn('[REDACTED]', bool_line['function'])

    def test_enforce_stack_trace_limits_keeps_most_recent_frames(self):
        frames = [
            {'filename': f'mod_{i}.py', 'lineno': i + 1, 'function': 'run'}
            for i in range(75)
        ]
        kept = enforce_stack_trace_limits(frames)
        self.assertEqual(len(kept), MAX_STACK_FRAMES)
        self.assertEqual(kept[0]['filename'], 'mod_25.py')
        self.assertEqual(kept[-1]['filename'], 'mod_74.py')

        wide_frames = [
            {
                'filename': 'f' * 450 + f'_{i}.py',
                'lineno': i + 1,
                'function': 'g' * 200,
            }
            for i in range(30)
        ]
        kept_wide = enforce_stack_trace_limits(wide_frames)
        formatted = '\n'.join(format_frame(f) for f in kept_wide)
        self.assertLessEqual(len(formatted), MAX_STACK_TRACE_CHARS)
        self.assertEqual(kept_wide[-1]['lineno'], 30)

    def test_serialize_bounded_payload_never_exceeds_64kb(self):
        # Craft a payload that exceeds 65,536 bytes via JSON escaping (\uXXXX).
        frames = [
            {'filename': 'f' * 100 + f'_{i}.py', 'lineno': i + 1, 'function': 'h' * 100}
            for i in range(50)
        ]
        payload = {
            'request_id': '550e8400-e29b-41d4-a716-446655440000',
            'method': 'POST',
            'route': 'api/test/',
            'exception_type': 'RuntimeError',
            'exception_message': 'é' * 2000,
            'stack_trace': frames,
        }
        raw = serialize_bounded_payload(payload, max_bytes=12_000)
        self.assertLessEqual(len(raw), 12_000)
        parsed = json.loads(raw.decode('utf-8'))
        self.assertEqual(set(parsed.keys()), set(payload.keys()))

        default_raw = serialize_bounded_payload(payload)
        self.assertLessEqual(len(default_raw), MAX_PAYLOAD_BYTES)
