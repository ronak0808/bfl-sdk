"""Django REST Framework exception-handler adapter for BFL."""

import logging

from rest_framework.views import exception_handler as drf_default_exception_handler

from .middleware import extract_request_metadata, get_django_client

logger = logging.getLogger('bfl_sdk')


def bfl_exception_handler(exc, context):
    """Wrap DRF's default handler to report handled 5xx exceptions safely.

    - Returns ``None`` unchanged for unhandled exceptions so Django middleware
      captures them once (no duplicates).
    - Ignores ordinary 4xx responses.
    - Always returns the original DRF response unchanged.
    """
    response = drf_default_exception_handler(exc, context)
    if response is None:
        return None

    status_code = getattr(response, 'status_code', None)
    if isinstance(status_code, int) and status_code >= 500:
        try:
            request = context.get('request') if isinstance(context, dict) else None
            method, route, request_id = extract_request_metadata(request)
            get_django_client().report(
                exc,
                method=method,
                route=route,
                request_id=request_id,
            )
        except Exception as err:
            logger.warning('BFL DRF capture failed (%s).', type(err).__name__)

    return response
