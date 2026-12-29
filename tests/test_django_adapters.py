import importlib
import logging
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from bfl_sdk.client import BFLClient, ReportResult
from bfl_sdk.config import BFLConfig

TEST_URL = 'http://127.0.0.1:8000/api/ingest/incidents/'
TEST_KEY = 'bfl_pk_12345678_' + 'D' * 43


class _ForbiddenRequest:
    """Request stub that raises if sensitive attributes are ever accessed."""

    def __init__(self, method='POST', route='api/orders/<int:pk>/charge/', request_id=None):
        self.method = method
        self.resolver_match = SimpleNamespace(route=route) if route is not None else None
        self.request_id = request_id

    def __getattr__(self, name):
        if name in {'body', 'GET', 'POST', 'COOKIES', 'headers', 'META', 'data', 'path'}:
            raise AssertionError(f'Adapter must not access request.{name}')
        raise AttributeError(name)


def _install_django_and_drf_stubs(drf_handler_impl, settings_bfl=None):
    django_mod = ModuleType('django')
    django_conf = ModuleType('django.conf')
    settings_obj = SimpleNamespace()
    if settings_bfl is not None:
        settings_obj.BFL = settings_bfl
    django_conf.settings = settings_obj

    rf_mod = ModuleType('rest_framework')
    rf_views = ModuleType('rest_framework.views')
    rf_views.exception_handler = drf_handler_impl

    return {
        'django': django_mod,
        'django.conf': django_conf,
        'rest_framework': rf_mod,
        'rest_framework.views': rf_views,
    }


class DjangoAndDRFAdapterTests(unittest.TestCase):
    def _load_adapters(self, drf_handler_impl, settings_bfl=None):
        stubs = _install_django_and_drf_stubs(drf_handler_impl, settings_bfl=settings_bfl)
        patcher = patch.dict(sys.modules, stubs)
        patcher.start()
        self.addCleanup(patcher.stop)

        for mod_name in ('bfl_sdk.django.middleware', 'bfl_sdk.django.drf'):
            sys.modules.pop(mod_name, None)

        middleware_mod = importlib.import_module('bfl_sdk.django.middleware')
        drf_mod = importlib.import_module('bfl_sdk.django.drf')
        self.addCleanup(middleware_mod.reset_django_client)
        return middleware_mod, drf_mod

    def test_middleware_captures_unhandled_exception_without_reading_sensitive_attrs(self):
        middleware_mod, _ = self._load_adapters(lambda exc, ctx: None)
        reports = []

        class FakeClient:
            def report(self, exc, **kwargs):
                reports.append((exc, kwargs))
                return ReportResult(sent=True, status_code=201)

        mw = middleware_mod.BFLCaptureMiddleware(lambda req: 'ok', client=FakeClient())
        request = _ForbiddenRequest(
            method='GET',
            route='api/orders/<int:pk>/unit-average/',
            request_id='550e8400-e29b-41d4-a716-446655440000',
        )
        exc = ZeroDivisionError('division by zero')

        result = mw.process_exception(request, exc)

        # Must return None so Django preserves normal exception handling.
        self.assertIsNone(result)
        self.assertEqual(len(reports), 1)
        self.assertIs(reports[0][0], exc)
        self.assertEqual(
            reports[0][1],
            {
                'method': 'GET',
                'route': 'api/orders/<int:pk>/unit-average/',
                'request_id': '550e8400-e29b-41d4-a716-446655440000',
            },
        )
        self.assertEqual(mw(request), 'ok')

    def test_middleware_swallows_sdk_failures_and_skips_ingest_route(self):
        middleware_mod, _ = self._load_adapters(lambda exc, ctx: None)

        class ExplodingClient:
            def report(self, exc, **kwargs):
                raise RuntimeError(f'sdk crash {TEST_KEY}')

        mw = middleware_mod.BFLCaptureMiddleware(lambda req: None, client=ExplodingClient())
        with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm:
            self.assertIsNone(mw.process_exception(_ForbiddenRequest(), RuntimeError('app error')))
        log_output = '\n'.join(cm.output)
        self.assertNotIn(TEST_KEY, log_output)
        self.assertNotIn('sdk crash', log_output)

        sent = []
        real_client = BFLClient(
            BFLConfig(url=TEST_URL, api_key=TEST_KEY, delivery_mode='sync'),
            transport=lambda *args: (sent.append(args), 201)[1],
        )
        mw_real = middleware_mod.BFLCaptureMiddleware(lambda req: None, client=real_client)
        self.assertIsNone(
            mw_real.process_exception(
                _ForbiddenRequest(route='api/ingest/incidents/'),
                RuntimeError('self error'),
            )
        )
        self.assertEqual(sent, [])

    def test_drf_reports_5xx_ignores_4xx_and_avoids_duplicate_on_none(self):
        responses = {}

        def fake_drf_default(exc, context):
            return responses.get(exc)

        middleware_mod, drf_mod = self._load_adapters(
            fake_drf_default,
            settings_bfl={'url': TEST_URL, 'api_key': TEST_KEY, 'delivery_mode': 'sync'},
        )
        reports = []
        fake_client = BFLClient(
            BFLConfig(url=TEST_URL, api_key=TEST_KEY, delivery_mode='sync'),
            transport=lambda *args: (reports.append(args), 201)[1],
        )
        with patch.object(drf_mod, 'get_django_client', return_value=fake_client):
            req = _ForbiddenRequest(method='POST', route='api/orders/<int:pk>/charge/')

            # Handled 5xx -> reported once, exact response returned unchanged.
            exc_503 = RuntimeError('gateway down (api_key=sk_test_fake_123).')
            resp_503 = SimpleNamespace(status_code=503, data={'detail': 'outage'})
            responses[exc_503] = resp_503
            self.assertIs(drf_mod.bfl_exception_handler(exc_503, {'request': req}), resp_503)
            self.assertEqual(len(reports), 1)

            # 4xx -> ignored completely.
            exc_400 = ValueError('bad input')
            resp_400 = SimpleNamespace(status_code=400, data={'detail': 'bad'})
            responses[exc_400] = resp_400
            self.assertIs(drf_mod.bfl_exception_handler(exc_400, {'request': req}), resp_400)
            self.assertEqual(len(reports), 1)

            # Unhandled (DRF returns None) -> NOT reported here; middleware handles it once.
            exc_unhandled = ZeroDivisionError('boom')
            responses[exc_unhandled] = None
            self.assertIsNone(drf_mod.bfl_exception_handler(exc_unhandled, {'request': req}))
            self.assertEqual(len(reports), 1)

            mw = middleware_mod.BFLCaptureMiddleware(lambda r: None, client=fake_client)
            self.assertIsNone(mw.process_exception(req, exc_unhandled))
            self.assertEqual(len(reports), 2)

    def test_drf_swallows_sdk_errors_and_preserves_5xx_response(self):
        resp_500 = SimpleNamespace(status_code=500, data={'detail': 'server error'})
        _, drf_mod = self._load_adapters(lambda exc, ctx: resp_500)

        class ExplodingClient:
            def report(self, exc, **kwargs):
                raise RuntimeError(f'drf sdk crash {TEST_KEY}')

        with patch.object(drf_mod, 'get_django_client', return_value=ExplodingClient()):
            with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm:
                returned = drf_mod.bfl_exception_handler(
                    RuntimeError('boom'),
                    {'request': _ForbiddenRequest()},
                )
        self.assertIs(returned, resp_500)
        log_output = '\n'.join(cm.output)
        self.assertNotIn(TEST_KEY, log_output)
        self.assertNotIn('drf sdk crash', log_output)

    def test_core_package_never_imports_django_or_drf(self):
        # Ensure importing core bfl_sdk modules in a clean interpreter leaves no Django/DRF refs.
        import subprocess

        proc = subprocess.run(
            [
                sys.executable,
                '-c',
                (
                    'import sys, bfl_sdk; '
                    'assert "django" not in sys.modules; '
                    'assert "rest_framework" not in sys.modules'
                ),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)

    def test_capture_django_exception_helper_and_lazy_export(self):
        middleware_mod, _ = self._load_adapters(lambda exc, ctx: None)
        reports = []

        class FakeClient:
            def report(self, exc, **kwargs):
                reports.append((exc, kwargs))
                return SimpleNamespace(sent=True, reason='sent')

        req = _ForbiddenRequest(method='POST', route='api/ledgers/process/', request_id='req-42')
        err = RuntimeError('caught view failure')

        result = middleware_mod.capture_django_exception(err, req, client=FakeClient())
        self.assertTrue(result.sent)
        self.assertEqual(len(reports), 1)
        self.assertIs(reports[0][0], err)
        self.assertEqual(
            reports[0][1],
            {'method': 'POST', 'route': 'api/ledgers/process/', 'request_id': 'req-42'},
        )

        class ExplodingClient:
            def report(self, exc, **kwargs):
                raise RuntimeError(f'boom {TEST_KEY}')

        with self.assertLogs('bfl_sdk', level=logging.WARNING) as cm:
            safe_res = middleware_mod.capture_django_exception(
                err, req, client=ExplodingClient()
            )
        self.assertIsNone(safe_res)
        self.assertNotIn(TEST_KEY, '\n'.join(cm.output))

        # Verify lazy export on bfl_sdk.django package does not import DRF eagerly.
        import bfl_sdk.django as django_pkg

        self.assertIn('capture_django_exception', django_pkg.__all__)
        self.assertIs(django_pkg.capture_django_exception, middleware_mod.capture_django_exception)
