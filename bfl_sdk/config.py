"""Configuration and validation for bfl-sdk."""

from dataclasses import dataclass
import ipaddress
import math
import os
from urllib.parse import urlsplit

DEFAULT_TIMEOUT = 2.0
DEFAULT_DELIVERY_MODE = 'sync'
DEFAULT_MAX_QUEUE_SIZE = 100
_SUPPORTED_DELIVERY_MODES = frozenset({'sync', 'async'})
_TRUE_VALUES = frozenset({'1', 'true', 'yes', 'on'})
_FALSE_VALUES = frozenset({'0', 'false', 'no', 'off'})
_LOOPBACK_HOSTNAMES = frozenset({'localhost', '127.0.0.1', '::1'})


def _is_loopback_host(hostname):
    lowered = hostname.lower()
    if lowered in _LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def _parse_bool_env(name, default):
    raw = os.getenv(name)
    if raw is None or raw.strip() == '':
        return default
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise ValueError(f'{name} must be a boolean value (true/false).')


def _parse_timeout_env(name, default):
    raw = os.getenv(name)
    if raw is None or raw.strip() == '':
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f'{name} must be a positive number.') from exc


def _parse_positive_int_env(name, default):
    raw = os.getenv(name)
    if raw is None or raw.strip() == '':
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f'{name} must be a positive integer.') from exc


@dataclass(frozen=True, repr=False)
class BFLConfig:
    """Validated runtime configuration for BFLClient.

    API keys are masked in ``__repr__`` and never included in error messages.
    """

    url: str = ''
    api_key: str = ''
    enabled: bool = True
    timeout: float = DEFAULT_TIMEOUT
    delivery_mode: str = DEFAULT_DELIVERY_MODE
    max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE

    def __post_init__(self):
        if not isinstance(self.enabled, bool):
            raise ValueError('enabled must be a boolean.')

        if isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float)):
            raise ValueError('timeout must be a positive finite number.')
        timeout_float = float(self.timeout)
        if not math.isfinite(timeout_float) or timeout_float <= 0:
            raise ValueError('timeout must be a positive finite number.')
        object.__setattr__(self, 'timeout', timeout_float)

        if not isinstance(self.delivery_mode, str) or (
            self.delivery_mode not in _SUPPORTED_DELIVERY_MODES
        ):
            raise ValueError("delivery_mode must be 'sync' or 'async'.")

        if isinstance(self.max_queue_size, bool) or not isinstance(
            self.max_queue_size, int
        ):
            raise ValueError('max_queue_size must be a positive integer.')
        if self.max_queue_size <= 0:
            raise ValueError('max_queue_size must be a positive integer.')

        if not isinstance(self.url, str):
            raise ValueError('url must be a string.')
        cleaned_url = self.url.strip()
        object.__setattr__(self, 'url', cleaned_url)

        if not isinstance(self.api_key, str):
            raise ValueError('api_key must be a string.')
        cleaned_key = self.api_key.strip()
        object.__setattr__(self, 'api_key', cleaned_key)

        if cleaned_url:
            parsed = urlsplit(cleaned_url)
            if parsed.scheme not in {'http', 'https'}:
                raise ValueError('url must use http:// or https://.')
            if not parsed.hostname:
                raise ValueError('url must include a valid hostname.')
            if parsed.username is not None or parsed.password is not None:
                raise ValueError('url must not contain embedded credentials.')
            if parsed.query or '?' in cleaned_url:
                raise ValueError('url must not contain query parameters.')
            if parsed.fragment or '#' in cleaned_url:
                raise ValueError('url must not contain a URL fragment.')
            if parsed.scheme == 'http' and not _is_loopback_host(parsed.hostname):
                raise ValueError(
                    'HTTPS is required for non-loopback BFL ingestion URLs.'
                )

    @property
    def is_active(self):
        return bool(self.enabled and self.url and self.api_key)

    def derive_project_api_base_url(self):
        """Return validated ``scheme://netloc`` base URL for project API endpoints."""
        if not self.url:
            return ''
        parsed = urlsplit(self.url)
        return f'{parsed.scheme}://{parsed.netloc}'

    @classmethod
    def from_env(
        cls,
        *,
        url=None,
        api_key=None,
        enabled=None,
        timeout=None,
        delivery_mode=None,
        max_queue_size=None,
    ):
        """Build a BFLConfig from explicit arguments with environment-variable fallbacks."""
        resolved_url = os.getenv('BFL_INGEST_URL', '') if url is None else url
        resolved_key = os.getenv('BFL_API_KEY', '') if api_key is None else api_key
        resolved_enabled = (
            _parse_bool_env('BFL_ENABLED', True) if enabled is None else enabled
        )
        resolved_timeout = (
            _parse_timeout_env('BFL_TIMEOUT_SECONDS', DEFAULT_TIMEOUT)
            if timeout is None
            else timeout
        )
        resolved_mode = (
            os.getenv('BFL_DELIVERY_MODE', DEFAULT_DELIVERY_MODE).strip()
            if delivery_mode is None
            else delivery_mode
        )
        resolved_queue_size = (
            _parse_positive_int_env('BFL_MAX_QUEUE_SIZE', DEFAULT_MAX_QUEUE_SIZE)
            if max_queue_size is None
            else max_queue_size
        )
        return cls(
            url=resolved_url,
            api_key=resolved_key,
            enabled=resolved_enabled,
            timeout=resolved_timeout,
            delivery_mode=resolved_mode,
            max_queue_size=resolved_queue_size,
        )

    def __repr__(self):
        masked_key = '[REDACTED]' if self.api_key else ''
        return (
            f"BFLConfig(url={self.url!r}, api_key={masked_key!r}, "
            f"enabled={self.enabled!r}, timeout={self.timeout!r}, "
            f"delivery_mode={self.delivery_mode!r}, "
            f"max_queue_size={self.max_queue_size!r})"
        )
