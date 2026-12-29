import math
import os
import unittest
from unittest.mock import patch

from bfl_sdk.config import BFLConfig


class BFLConfigTests(unittest.TestCase):
    def test_defaults_and_inactive_when_missing_url_or_key(self):
        cfg = BFLConfig()
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.timeout, 2.0)
        self.assertEqual(cfg.delivery_mode, 'sync')
        self.assertFalse(cfg.is_active)

        url_only = BFLConfig(url='http://127.0.0.1:8000/api/ingest/incidents/')
        self.assertFalse(url_only.is_active)

        key_only = BFLConfig(api_key='bfl_pk_12345678_' + 'a' * 43)
        self.assertFalse(key_only.is_active)

        disabled = BFLConfig(
            url='https://bfl.example.com/api/ingest/incidents/',
            api_key='bfl_pk_12345678_' + 'a' * 43,
            enabled=False,
        )
        self.assertFalse(disabled.is_active)

    def test_from_env_and_explicit_overrides(self):
        key = 'bfl_pk_deadbeef_' + 'k' * 43
        env = {
            'BFL_INGEST_URL': 'http://localhost:8000/api/ingest/incidents/',
            'BFL_API_KEY': key,
            'BFL_ENABLED': 'true',
            'BFL_TIMEOUT_SECONDS': '3.5',
            'BFL_DELIVERY_MODE': 'sync',
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = BFLConfig.from_env()
            self.assertTrue(cfg.is_active)
            self.assertEqual(cfg.url, env['BFL_INGEST_URL'])
            self.assertEqual(cfg.api_key, key)
            self.assertEqual(cfg.timeout, 3.5)

            overridden = BFLConfig.from_env(enabled=False, timeout=1.25)
            self.assertFalse(overridden.is_active)
            self.assertEqual(overridden.timeout, 1.25)

    def test_from_env_disabled_false_values(self):
        for raw in ('0', 'false', 'False', 'no', 'off'):
            with patch.dict(os.environ, {'BFL_ENABLED': raw}, clear=True):
                self.assertFalse(BFLConfig.from_env().enabled)

        with patch.dict(os.environ, {'BFL_ENABLED': 'maybe'}, clear=True):
            with self.assertRaises(ValueError):
                BFLConfig.from_env()

    def test_url_scheme_and_https_requirement_for_non_loopback(self):
        for valid_url in (
            'http://127.0.0.1:8000/api/ingest/incidents/',
            'http://localhost:8000/api/ingest/incidents/',
            'http://[::1]:8000/api/ingest/incidents/',
            'https://bfl.example.com/api/ingest/incidents/',
        ):
            cfg = BFLConfig(url=valid_url, api_key='bfl_pk_00000000_' + 'a' * 43)
            self.assertTrue(cfg.is_active)

        for invalid_url in (
            'ftp://bfl.example.com/ingest/',
            'file:///etc/passwd',
            'http://bfl.example.com/api/ingest/incidents/',
            'http://10.0.0.5:8000/api/ingest/incidents/',
            'https:///no-host/',
            'https://user:pass@bfl.example.com/api/ingest/incidents/',
            'https://bfl.example.com/api/ingest/incidents/?api_key=secret',
            'http://127.0.0.1:8000/api/ingest/incidents/?',
            'https://bfl.example.com/api/ingest/incidents/#fragment_secret',
            'http://localhost:8000/api/ingest/incidents/#',
        ):
            with self.assertRaises(ValueError) as ctx:
                BFLConfig(url=invalid_url, api_key='bfl_pk_00000000_' + 'a' * 43)
            self.assertNotIn('secret', str(ctx.exception))

    def test_invalid_timeout_and_delivery_mode_rejected(self):
        for bad_timeout in (0, -1, True, False, '2.0', math.inf, math.nan):
            with self.assertRaises(ValueError):
                BFLConfig(timeout=bad_timeout)

        with self.assertRaises(ValueError):
            BFLConfig(delivery_mode='queue')

        for bad_size in (0, -5, True, False, '10', 2.5):
            with self.assertRaises(ValueError):
                BFLConfig(max_queue_size=bad_size)

        async_cfg = BFLConfig(delivery_mode='async', max_queue_size=25)
        self.assertEqual(async_cfg.delivery_mode, 'async')
        self.assertEqual(async_cfg.max_queue_size, 25)

        with patch.dict(
            os.environ,
            {'BFL_DELIVERY_MODE': 'async', 'BFL_MAX_QUEUE_SIZE': '50'},
            clear=True,
        ):
            env_cfg = BFLConfig.from_env()
            self.assertEqual(env_cfg.delivery_mode, 'async')
            self.assertEqual(env_cfg.max_queue_size, 50)

        with patch.dict(os.environ, {'BFL_MAX_QUEUE_SIZE': 'not-an-int'}, clear=True):
            with self.assertRaises(ValueError):
                BFLConfig.from_env()

    def test_repr_never_exposes_api_key(self):
        secret_key = 'bfl_pk_abcdef12_' + 'Z' * 43
        cfg = BFLConfig(
            url='https://bfl.example.com/api/ingest/incidents/',
            api_key=secret_key,
        )
        rendered = repr(cfg)
        self.assertNotIn(secret_key, rendered)
        self.assertIn('[REDACTED]', rendered)

        empty_cfg = BFLConfig()
        self.assertNotIn('[REDACTED]', repr(empty_cfg))
