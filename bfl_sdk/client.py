"""Stdlib HTTP client for Backend Failure Lens (sync default, optional async queue)."""

import atexit
from collections import deque
from dataclasses import dataclass
import json
import logging
import socket
import threading
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import weakref

from .extractor import extract_incident_payload
from .sanitize import MAX_PAYLOAD_BYTES, serialize_bounded_payload

logger = logging.getLogger('bfl_sdk')

API_KEY_HEADER = 'X-BFL-API-Key'
MAX_RESPONSE_BYTES = 65_536
_thread_state = threading.local()


@dataclass(frozen=True)
class ReportResult:
    """Safe summary returned by BFLClient.report() (never contains secrets)."""

    sent: bool
    status_code: int | None = None
    reason: str = ''


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable HTTP redirects so X-BFL-API-Key is never sent to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_DEFAULT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _default_urllib_transport(url, body_bytes, headers, timeout):
    request = urllib.request.Request(
        url,
        data=body_bytes,
        headers=headers,
        method='POST',
    )
    with _DEFAULT_OPENER.open(request, timeout=timeout) as response:
        return int(response.getcode())


def _default_json_request(method, url, headers, body_bytes, timeout):
    """Send a JSON HTTP request without redirects and read a bounded response."""
    request = urllib.request.Request(
        url,
        data=body_bytes,
        headers=headers,
        method=method,
    )
    with _DEFAULT_OPENER.open(request, timeout=timeout) as response:
        status_code = int(response.getcode())
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            return status_code, None, 'response_too_large'
        if not raw:
            return status_code, None, ''
        try:
            return status_code, json.loads(raw.decode('utf-8')), ''
        except (UnicodeDecodeError, ValueError):
            return status_code, None, 'invalid_json'


def _normalize_path(value):
    path = str(value or '').split('?', 1)[0].strip()
    if not path:
        return ''
    if not path.startswith('/'):
        path = f'/{path}'
    return path.rstrip('/') or '/'


def _shutdown_weak_client(client_ref):
    client = client_ref()
    if client is not None:
        client.shutdown(timeout=min(client.config.timeout, 2.0))


class BFLClient:
    """Fail-safe reporter sending sanitized exception payloads to BFL.

    In ``delivery_mode="sync"`` (default), no worker thread is ever created.
    In ``delivery_mode="async"``, a single daemon worker thread consuming a
    bounded in-memory queue (protected by a Condition) is started lazily on the
    first active report.
    """

    def __init__(self, config, *, transport=None):
        self.config = config
        self._transport = transport or _default_urllib_transport
        self._ingest_path = (
            _normalize_path(urlsplit(config.url).path) if config.url else ''
        )
        self._cond = threading.Condition()
        self._queue = None
        self._worker = None
        self._stopping = False
        self._abandon_pending = False
        self._atexit_registered = False

    def _is_ingest_route(self, route):
        if not self._ingest_path or not route:
            return False
        return _normalize_path(route) == self._ingest_path

    def _deliver(self, body_bytes, headers):
        """Send one already-sanitized payload with full safety and logging guards."""
        _thread_state.reporting = True
        try:
            status_code = int(
                self._transport(
                    self.config.url,
                    body_bytes,
                    headers,
                    self.config.timeout,
                )
            )
            if 200 <= status_code < 300:
                return ReportResult(sent=True, status_code=status_code)
            if 300 <= status_code < 400:
                logger.warning('BFL report rejected redirect (HTTP %s).', status_code)
                return ReportResult(
                    sent=False,
                    status_code=status_code,
                    reason='redirect_blocked',
                )
            logger.warning('BFL report failed (HTTP %s).', status_code)
            return ReportResult(
                sent=False,
                status_code=status_code,
                reason='http_error',
            )
        except urllib.error.HTTPError as exc:
            code = exc.code if isinstance(exc.code, int) else None
            if code is not None and 300 <= code < 400:
                logger.warning('BFL report rejected redirect (HTTP %s).', code)
                return ReportResult(
                    sent=False,
                    status_code=code,
                    reason='redirect_blocked',
                )
            logger.warning('BFL report failed (HTTP %s).', code)
            return ReportResult(sent=False, status_code=code, reason='http_error')
        except (TimeoutError, socket.timeout):
            logger.warning('BFL report timed out.')
            return ReportResult(sent=False, reason='timeout')
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                logger.warning('BFL report timed out.')
                return ReportResult(sent=False, reason='timeout')
            logger.warning(
                'BFL report connection failed (%s).',
                type(exc.reason).__name__,
            )
            return ReportResult(sent=False, reason='connection_error')
        except Exception as exc:
            logger.warning('BFL report failed (%s).', type(exc).__name__)
            return ReportResult(sent=False, reason='error')
        finally:
            _thread_state.reporting = False

    def _worker_loop(self):
        while True:
            with self._cond:
                while not self._queue and not self._stopping and not self._abandon_pending:
                    self._cond.wait()
                if self._abandon_pending:
                    return
                if not self._queue and self._stopping:
                    return
                body_bytes, headers = self._queue.popleft()
            try:
                self._deliver(body_bytes, headers)
            except Exception as exc:
                logger.warning('BFL worker error (%s).', type(exc).__name__)

    def _enqueue(self, body_bytes, headers):
        with self._cond:
            if self._stopping:
                return ReportResult(sent=False, reason='shutting_down')
            if self._queue is None:
                self._queue = deque()
            if len(self._queue) >= self.config.max_queue_size:
                logger.warning('BFL report queue is full; dropping event.')
                return ReportResult(sent=False, reason='queue_full')
            if self._worker is None or not self._worker.is_alive():
                worker = threading.Thread(
                    target=self._worker_loop,
                    name='bfl-sdk-worker',
                    daemon=True,
                )
                self._worker = worker
                worker.start()
                if not self._atexit_registered:
                    client_ref = weakref.ref(self)
                    atexit.register(_shutdown_weak_client, client_ref)
                    self._atexit_registered = True
            self._queue.append((body_bytes, headers))
            self._cond.notify()
        return ReportResult(sent=False, reason='queued')

    def shutdown(self, timeout=None):
        """Stop accepting new reports and wait up to ``timeout`` for pending work.

        Coordinated under the same Condition lock as ``_enqueue()`` so no report
        can ever be accepted after shutdown begins, and no sentinel can be
        dropped when the queue is full. If the worker is still alive when
        ``timeout`` expires, remaining queued items are cleared and abandoned
        so the worker exits as soon as its in-flight call finishes.
        """
        with self._cond:
            self._stopping = True
            worker = self._worker
            self._cond.notify_all()
            if worker is None:
                return

        wait_timeout = self.config.timeout if timeout is None else max(float(timeout), 0.0)
        worker.join(timeout=wait_timeout)

        if worker.is_alive():
            with self._cond:
                self._abandon_pending = True
                dropped = len(self._queue) if self._queue is not None else 0
                if self._queue is not None:
                    self._queue.clear()
                self._cond.notify_all()
            if dropped:
                logger.warning(
                    'BFL shutdown timed out; abandoned %s pending event(s).',
                    dropped,
                )

    def report(
        self,
        exception,
        *,
        method='UNKNOWN',
        route='unknown',
        request_id=None,
    ):
        """Extract, sanitize, and deliver (or enqueue) exception evidence safely."""
        if not self.config.is_active:
            return ReportResult(sent=False, reason='disabled')

        if getattr(_thread_state, 'reporting', False):
            return ReportResult(sent=False, reason='recursion_guard')

        if self._is_ingest_route(route):
            return ReportResult(sent=False, reason='ingest_route_guard')

        try:
            payload = extract_incident_payload(
                exception,
                method=method,
                route=route,
                request_id=request_id,
            )
            body_bytes = serialize_bounded_payload(payload, max_bytes=MAX_PAYLOAD_BYTES)
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                API_KEY_HEADER: self.config.api_key,
            }
        except Exception as exc:
            logger.warning('BFL report preparation failed (%s).', type(exc).__name__)
            return ReportResult(sent=False, reason='error')

        if self.config.delivery_mode == 'async':
            return self._enqueue(body_bytes, headers)

        return self._deliver(body_bytes, headers)

    def _project_headers(self, *, include_content_type=False):
        headers = {
            'Accept': 'application/json',
            API_KEY_HEADER: self.config.api_key,
        }
        if include_content_type:
            headers['Content-Type'] = 'application/json'
        return headers

    def _validate_project_request(self, incident_id):
        if not self.config.url or not self.config.api_key:
            return None, 'missing_configuration'
        if isinstance(incident_id, bool) or not isinstance(incident_id, int) or incident_id <= 0:
            return None, 'invalid_incident_id'
        base_url = self.config.derive_project_api_base_url()
        if not base_url:
            return None, 'missing_configuration'
        return base_url, ''

    def _send_project_json(self, method, url, headers, body_bytes=None):
        try:
            status_code, data, err = _default_json_request(
                method,
                url,
                headers,
                body_bytes,
                self.config.timeout,
            )
            if 300 <= status_code < 400:
                return status_code, None, 'redirect_blocked'
            if err:
                return status_code, None, err
            if 200 <= status_code < 300:
                return status_code, data, ''
            return status_code, data, 'http_error'
        except urllib.error.HTTPError as exc:
            code = exc.code if isinstance(exc.code, int) else None
            if code is not None and 300 <= code < 400:
                return code, None, 'redirect_blocked'
            return code, None, 'http_error'
        except (TimeoutError, socket.timeout):
            return None, None, 'timeout'
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                return None, None, 'timeout'
            return None, None, 'connection_error'
        except Exception:
            return None, None, 'error'

    def fetch_project_incident(self, incident_id):
        """Fetch minimal incident metadata strictly for this project's API key."""
        base_url, err = self._validate_project_request(incident_id)
        if err:
            return None, None, err
        url = f'{base_url}/api/project/incidents/{incident_id}/'
        status_code, data, req_err = self._send_project_json(
            'GET',
            url,
            self._project_headers(include_content_type=False),
            None,
        )
        if req_err:
            return status_code, None, req_err
        if not isinstance(data, dict):
            return status_code, None, 'invalid_json'
        return status_code, data, ''

    def report_verification(self, incident_id, payload):
        """Submit a small, structured regression-verification report to BFL."""
        base_url, err = self._validate_project_request(incident_id)
        if err:
            return ReportResult(sent=False, reason=err)
        if not isinstance(payload, dict):
            return ReportResult(sent=False, reason='invalid_payload')
        try:
            body_bytes = json.dumps(
                payload,
                allow_nan=False,
                separators=(',', ':'),
            ).encode('utf-8')
        except (TypeError, ValueError):
            return ReportResult(sent=False, reason='payload_error')
        if len(body_bytes) > 8_192:
            return ReportResult(sent=False, reason='payload_too_large')
        url = f'{base_url}/api/project/incidents/{incident_id}/verifications/'
        status_code, _data, req_err = self._send_project_json(
            'POST',
            url,
            self._project_headers(include_content_type=True),
            body_bytes,
        )
        if req_err:
            return ReportResult(sent=False, status_code=status_code, reason=req_err)
        return ReportResult(sent=True, status_code=status_code)
