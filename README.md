# bfl-sdk

Minimal, zero-dependency Python SDK for reporting sanitized exception evidence to **Backend Failure Lens (BFL)**.

The core package (`bfl_sdk`) uses the Python standard library only. Optional Django and DRF adapters live under `bfl_sdk.django` and import Django/DRF only when used.

## Installation

> **Release status:** Version `0.1.0` is prepared for release under the MIT License and is **not yet published** on PyPI or GitHub Releases.

### From release wheel files (recommended once released)

Download `bfl_sdk-0.1.0-py3-none-any.whl` from the release assets, verify its SHA-256 checksum, and install it into your project's virtual environment:

```bash
pip install /path/to/bfl_sdk-0.1.0-py3-none-any.whl
```

### Local development installation

```bash
cd /path/to/bfl-sdk
python3.13 -m venv .venv
source .venv/bin/activate
pip install -e .
```

*(Running the SDK tests requires no third-party packages: `python3.13 -m unittest discover -s tests -v`.)*

### Future PyPI installation

Once published to PyPI:

```bash
pip install bfl-sdk
```

## Configuration

Configure via explicit `BFLConfig` arguments, Django `settings.BFL`, or environment variables (explicit arguments take precedence):

| Environment Variable | Field / `settings.BFL` key | Default | Notes |
| --- | --- | --- | --- |
| `BFL_INGEST_URL` | `url` | `""` | Must be `http://` (loopback only) or `https://`; no userinfo, query strings, or fragments |
| `BFL_API_KEY` | `api_key` | `""` | Project key (`bfl_pk_...`), masked in `repr()` |
| `BFL_ENABLED` | `enabled` | `True` | SDK is a no-op when `False`, or when `url`/`api_key` is empty |
| `BFL_TIMEOUT_SECONDS` | `timeout` | `2.0` | Positive finite number (seconds) |
| `BFL_DELIVERY_MODE` | `delivery_mode` | `"sync"` | `"sync"` (default) or `"async"` (bounded queue + single daemon worker) |
| `BFL_MAX_QUEUE_SIZE` | `max_queue_size` | `100` | Positive integer capacity for async mode |

## Basic Usage (Framework-Independent)

```python
from bfl_sdk import BFLClient, BFLConfig

config = BFLConfig.from_env()
client = BFLClient(config)

try:
    1 / 0
except ZeroDivisionError as exc:
    result = client.report(
        exc,
        method="GET",
        route="api/orders/<int:pk>/unit-average/",
    )
    print(result.sent, result.status_code, result.reason)
```

## Django Integration

Install `bfl-sdk` into the Django project's environment, then add `BFLCaptureMiddleware` **last** in `MIDDLEWARE` so its `process_exception()` hook runs first when an unhandled exception escapes a view:

```python
MIDDLEWARE = [
    # ... existing Django middleware ...
    "bfl_sdk.django.middleware.BFLCaptureMiddleware",
]

# Optional settings dictionary (environment variables also work):
BFL = {
    "url": "http://127.0.0.1:8000/api/ingest/incidents/",
    "api_key": os.getenv("BFL_API_KEY", ""),
    "delivery_mode": "async",  # or "sync"
    "max_queue_size": 100,
}
```

## Django REST Framework (DRF) Integration

Configure DRF's exception handler so handled `5xx` `APIException` responses are also reported while `4xx` responses are ignored and unhandled exceptions pass through to `BFLCaptureMiddleware` once (no duplicates):

```python
REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "bfl_sdk.django.drf.bfl_exception_handler",
}
```

Plain Django projects without DRF can import `bfl_sdk.django.middleware` without installing `djangorestframework`. Both adapters share the same `BFLClient` instance via `get_django_client()`.

## Explicit Capture for Caught Exceptions

When a view catches an exception and returns a custom response (for example, HTTP `422` or `502`), middleware and DRF's exception handler do not see it. Use the public `capture_django_exception(exc, request)` helper inside the `except` block:

```python
from bfl_sdk.django import capture_django_exception

try:
    result = process_request()
except Exception as exc:
    logger.exception("Processing failed")
    capture_django_exception(exc, request)
    return Response({"error": "Unable to process request."}, status=502)
```

`capture_django_exception()` is lazily exported from `bfl_sdk.django` (and also available from `bfl_sdk.django.middleware`). It reuses `extract_request_metadata()` and `BFLClient.report()` with the exact same sanitization and safety guarantees, never raises into host application code, and is reused internally by `BFLCaptureMiddleware.process_exception()`.

> **Status:** Version `0.1.0` prepared for release (MIT License) — **not yet published** on PyPI or GitHub Releases.

## Sync vs Async Delivery

- **`delivery_mode="sync"` (default):** Sends each report inline on the calling thread with the configured timeout. No worker thread is created. Returns `ReportResult(sent=True, status_code=201)` on success.
- **`delivery_mode="async"` (opt-in):** Extracts and sanitizes the payload on the calling thread, then enqueues the serialized bytes into a bounded `queue.Queue(maxsize=max_queue_size)`. A single daemon worker thread (`bfl-sdk-worker`) starts lazily on the first active report and reuses the same HTTP safeguards (timeout, no redirects, recursion guard, safe logging, no retries). Returns `ReportResult(sent=False, reason="queued")` when enqueued.

### Queue-Full & Shutdown Behavior

- **Queue full:** Enqueueing checks the bounded capacity under a lock without ever blocking application requests. New reports are dropped safely with a minimal warning and return `ReportResult(sent=False, reason="queue_full")`.
- **Worker errors:** Delivery failures inside the worker are caught and logged (status code or class name only) without terminating the worker thread.
- **Race-free shutdown:** `shutdown(timeout=...)` (also registered best-effort via `atexit` using a weak reference) sets the stopping state under the same `threading.Condition` lock used by `_enqueue()`. No report can be accepted after shutdown begins (subsequent calls return `ReportResult(sent=False, reason="shutting_down")`), the worker cannot restart, and no stop sentinel is required even when the queue is full.
- **Shutdown timeout & delivery loss:** If the worker does not finish within `timeout`, `shutdown()` sets an abandon flag, clears any remaining queued items (logging only the count), and notifies the worker so it exits immediately after its current in-flight HTTP call finishes. Pending reports may be lost when the queue is full, when shutdown times out, or on abrupt process termination (`SIGKILL`/crash).

## Data Collected vs Excluded

**Collected (matches BFL's strict allowlist):**
- `request_id` (validated UUID from `request.request_id` or freshly generated UUID v4)
- `method` (uppercase, max `16` chars)
- `route` (`request.resolver_match.route` with query string stripped, sanitized, max `255` chars; fallback `'unknown'`)
- `exception_type` (class name, max `255` chars)
- `exception_message` (sanitized locally before truncation to `2,000` chars)
- `stack_trace` (up to `50` most recent frames, strictly `filename`, `lineno`, `function`, sanitized, formatted total `<= 10,000` chars)

**Deliberately excluded:**
- Request bodies (`body`, `data`, `POST`), query parameters (`GET`), cookies (`COOKIES`), and headers (`Authorization`, `Cookie`, `X-BFL-API-Key`)
- Raw paths with query strings
- Local variables and source-code lines
- Benchmark ground-truth metadata

## Run Tests

```bash
python3.13 -m unittest discover -s tests -v
```

## Limitations

- Single-attempt delivery (no retries).
- In-memory async queue can drop events when full or lose queued events on abrupt process exit.
- Regex redaction targets common credential formats and cannot guarantee catching arbitrary unlabelled secrets in free-form text.
- HTTPS is required for non-loopback ingestion URLs; plain HTTP is allowed only for `localhost`, `127.0.0.1`, and `::1`.
