"""Django middleware adapter for reporting unhandled exceptions to BFL."""

import logging
import threading

from django.conf import settings

from ..client import BFLClient
from ..config import BFLConfig

logger = logging.getLogger('bfl_sdk')

_client_lock = threading.Lock()
_default_client = None


def _build_config_from_django():
    raw_cfg = getattr(settings, 'BFL', None)
    if isinstance(raw_cfg, BFLConfig):
        return raw_cfg
    if isinstance(raw_cfg, dict):
        return BFLConfig.from_env(
            url=raw_cfg.get('url'),
            api_key=raw_cfg.get('api_key'),
            enabled=raw_cfg.get('enabled'),
            timeout=raw_cfg.get('timeout'),
            delivery_mode=raw_cfg.get('delivery_mode'),
            max_queue_size=raw_cfg.get('max_queue_size'),
        )
    return BFLConfig.from_env()


def get_django_client():
    """Return a shared BFLClient configured from settings.BFL and environment."""
    global _default_client
    with _client_lock:
        if _default_client is None:
            _default_client = BFLClient(_build_config_from_django())
        return _default_client


def reset_django_client():
    """Clear the cached shared client (intended for tests or reconfiguration)."""
    global _default_client
    with _client_lock:
        old = _default_client
        _default_client = None
    if old is not None:
        old.shutdown()


def extract_request_metadata(request):
    """Extract strictly method, resolved route template, and request_id only.

    Never reads request.body, GET, POST, data, COOKIES, headers, or raw paths.
    """
    if request is None:
        return 'UNKNOWN', 'unknown', None

    method = getattr(request, 'method', None) or 'UNKNOWN'
    resolver_match = getattr(request, 'resolver_match', None)
    raw_route = getattr(resolver_match, 'route', None) if resolver_match is not None else None
    route = raw_route if raw_route is not None else 'unknown'
    request_id = getattr(request, 'request_id', None)
    return method, route, request_id


def capture_django_exception(exception, request, *, client=None):
    """Report a caught exception from a Django/DRF view via the SDK pipeline.

    Reuses ``extract_request_metadata()`` and ``BFLClient.report()``. Never
    raises into host application code and never inspects request bodies,
    headers, cookies, query strings, or uploaded files.
    """
    try:
        method, route, request_id = extract_request_metadata(request)
        target_client = client if client is not None else get_django_client()
        return target_client.report(
            exception,
            method=method,
            route=route,
            request_id=request_id,
        )
    except Exception as exc:
        logger.warning('BFL explicit capture failed (%s).', type(exc).__name__)
        return None


class BFLCaptureMiddleware:
    """Capture unhandled Django view exceptions without altering normal responses.

    Place last in MIDDLEWARE so process_exception() runs before outer middleware.
    """

    def __init__(self, get_response, client=None):
        self.get_response = get_response
        self._client = client

    def __call__(self, request):
        return self.get_response(request)

    def _get_client(self):
        return self._client if self._client is not None else get_django_client()

    def process_exception(self, request, exception):
        capture_django_exception(exception, request, client=self._get_client())
        return None
