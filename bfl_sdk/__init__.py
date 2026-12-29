"""Standalone zero-dependency Python SDK core for Backend Failure Lens."""

from .client import BFLClient, ReportResult
from .config import BFLConfig
from .extractor import extract_incident_payload
from .sanitize import sanitize_text

__all__ = [
    'BFLClient',
    'BFLConfig',
    'ReportResult',
    'extract_incident_payload',
    'sanitize_text',
]
