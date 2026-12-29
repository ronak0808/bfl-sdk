"""Framework-independent exception evidence extractor for bfl-sdk."""

import traceback
import uuid

from .sanitize import (
    MAX_EXCEPTION_MESSAGE_LENGTH,
    MAX_EXCEPTION_TYPE_LENGTH,
    MAX_METHOD_LENGTH,
    MAX_ROUTE_LENGTH,
    enforce_stack_trace_limits,
    sanitize_frame,
    sanitize_text,
)


def _resolve_request_id(request_id):
    if isinstance(request_id, uuid.UUID):
        return str(request_id)
    if isinstance(request_id, str) and request_id.strip():
        try:
            return str(uuid.UUID(request_id.strip()))
        except (ValueError, TypeError, AttributeError):
            pass
    return str(uuid.uuid4())


def _resolve_method(method):
    if not method:
        return 'UNKNOWN'
    cleaned = str(method).strip().upper()
    return (cleaned or 'UNKNOWN')[:MAX_METHOD_LENGTH]


def _resolve_route(route):
    if not route:
        return 'unknown'
    # Never include query parameters even if a caller passes a raw path+query.
    without_query = str(route).split('?', 1)[0].strip()
    if not without_query:
        return 'unknown'
    return sanitize_text(without_query, max_length=MAX_ROUTE_LENGTH) or 'unknown'


def _extract_exception_message(exception):
    try:
        raw_message = str(exception)
    except Exception:
        return ''
    return sanitize_text(raw_message, max_length=MAX_EXCEPTION_MESSAGE_LENGTH)


def _extract_frames(exception):
    tb = getattr(exception, '__traceback__', None)
    if tb is None:
        return []
    try:
        extracted = traceback.extract_tb(tb)
    except Exception:
        return []

    frames = [
        sanitize_frame(frame.filename, frame.lineno, frame.name)
        for frame in extracted
    ]
    return enforce_stack_trace_limits(frames)


def extract_incident_payload(
    exception,
    *,
    method='UNKNOWN',
    route='unknown',
    request_id=None,
):
    """Build the strict 6-field JSON payload accepted by BFL's ingestion API.

    Never reads request bodies, headers, cookies, query parameters, local
    variables, or source-code lines, and never imports Django or DRF.
    """
    exception_type = (
        (type(exception).__name__ or 'Exception').strip()[:MAX_EXCEPTION_TYPE_LENGTH]
    )
    return {
        'request_id': _resolve_request_id(request_id),
        'method': _resolve_method(method),
        'route': _resolve_route(route),
        'exception_type': exception_type,
        'exception_message': _extract_exception_message(exception),
        'stack_trace': _extract_frames(exception),
    }
