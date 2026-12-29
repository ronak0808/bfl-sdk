"""Local sanitization, field limits, and payload-size enforcement for bfl-sdk."""

import json
import re

MAX_METHOD_LENGTH = 16
MAX_ROUTE_LENGTH = 255
MAX_EXCEPTION_TYPE_LENGTH = 255
MAX_EXCEPTION_MESSAGE_LENGTH = 2000
MAX_FRAME_FILENAME_LENGTH = 500
MAX_FRAME_FUNCTION_LENGTH = 255
MAX_FRAME_LINENO = 10_000_000
MAX_STACK_FRAMES = 50
MAX_STACK_TRACE_CHARS = 10_000
MAX_PAYLOAD_BYTES = 65_536

REDACTED = '[REDACTED]'

_URL_USERINFO_RE = re.compile(r'(://)[^/\s@]+(@)')
_BEARER_TOKEN_RE = re.compile(r'(?i)\b(bearer\s+)[^\s,;\]}"\')]+')
_SENSITIVE_KV_RE = re.compile(
    r'(?i)'
    r'(?P<prefix>["\']?\b(?:[\w-]*(?:password|passwd|pwd|secret|token|api[-_\s]?key|private[-_\s]?key|authorization|set-cookie|cookie)[\w-]*)\b["\']?'
    r'\s*[:=]\s*)'
    r'(?:(?P<dquote>")(?:\\.|[^"\\])*"'
    r"|(?P<squote>')(?:\\.|[^'\\])*'"
    r'|(?P<auth_scheme>(?:basic|digest|token|bearer)\s+)?(?P<unquoted>\[REDACTED\]|[^\s&,;\]})]+))'
)


def _redact_sensitive_kv(match):
    prefix = match.group('prefix')
    if match.group('dquote'):
        return f'{prefix}"{REDACTED}"'
    if match.group('squote'):
        return f"{prefix}'{REDACTED}'"
    auth_scheme = match.group('auth_scheme') or ''
    return f'{prefix}{auth_scheme}{REDACTED}'


def sanitize_text(text, max_length=MAX_EXCEPTION_MESSAGE_LENGTH):
    """Redact common credential patterns and cap length after redaction."""
    if not text:
        return ''
    message = str(text)
    if not message:
        return ''
    message = _URL_USERINFO_RE.sub(rf'\1{REDACTED}\2', message)
    message = _BEARER_TOKEN_RE.sub(rf'\1{REDACTED}', message)
    message = _SENSITIVE_KV_RE.sub(_redact_sensitive_kv, message)
    return message[:max_length]


def format_frame(frame):
    return f"{frame['filename']}:{frame['lineno']} in {frame['function']}"


def sanitize_frame(filename, lineno, function):
    """Return a strict 3-key sanitized stack frame dict."""
    safe_filename = sanitize_text(filename, max_length=MAX_FRAME_FILENAME_LENGTH).strip()
    safe_filename = safe_filename or 'unknown'
    safe_function = sanitize_text(function, max_length=MAX_FRAME_FUNCTION_LENGTH).strip()
    safe_function = safe_function or 'unknown'
    if isinstance(lineno, bool) or not isinstance(lineno, int) or lineno < 1:
        safe_lineno = 1
    else:
        safe_lineno = min(lineno, MAX_FRAME_LINENO)
    return {
        'filename': safe_filename,
        'lineno': safe_lineno,
        'function': safe_function,
    }


def enforce_stack_trace_limits(frames):
    """Keep the most recent frames within MAX_STACK_FRAMES and MAX_STACK_TRACE_CHARS."""
    recent = frames[-MAX_STACK_FRAMES:]
    selected = []
    total_chars = 0
    for frame in reversed(recent):
        formatted_len = len(format_frame(frame))
        separator = 1 if selected else 0
        next_total = total_chars + separator + formatted_len
        if next_total > MAX_STACK_TRACE_CHARS:
            break
        selected.append(frame)
        total_chars = next_total
    selected.reverse()
    return selected


def _encode_json(payload):
    return json.dumps(
        payload,
        ensure_ascii=True,
        separators=(',', ':'),
        allow_nan=False,
    ).encode('utf-8')


def serialize_bounded_payload(payload, max_bytes=MAX_PAYLOAD_BYTES):
    """Serialize payload as UTF-8 JSON guaranteed not to exceed max_bytes."""
    bounded = {
        **payload,
        'stack_trace': list(payload.get('stack_trace', [])),
    }
    encoded = _encode_json(bounded)
    if len(encoded) <= max_bytes:
        return encoded

    # Drop oldest frames first to keep the frames closest to the failure.
    while bounded['stack_trace'] and len(encoded) > max_bytes:
        bounded['stack_trace'].pop(0)
        encoded = _encode_json(bounded)

    # If still oversized, progressively trim exception_message.
    message = bounded.get('exception_message', '')
    while message and len(encoded) > max_bytes:
        excess = len(encoded) - max_bytes
        trim = max(excess, 1)
        message = message[:-trim]
        bounded['exception_message'] = message
        encoded = _encode_json(bounded)

    return encoded
