"""Authorized advertisement source connectors.

Every provider lives behind the same contract (``BaseConnector``) and declares
its real access state. A provider is never shown as available because an
environment variable merely exists: Meta needs a working Chromium, TikTok needs
approved research credentials, and sources without a documented free bulk API
report ``APPROVAL_REQUIRED`` instead of pretending to work.
"""
from __future__ import annotations

from .base import (
    APPROVAL_REQUIRED,
    AVAILABLE,
    NOT_CONFIGURED,
    UNAVAILABLE,
    BaseConnector,
    ConnectorError,
    ConnectorResult,
    ProviderInfo,
    SearchRequest,
)
from .catalog import registry, get_connector, provider_infos

__all__ = [
    "APPROVAL_REQUIRED",
    "AVAILABLE",
    "NOT_CONFIGURED",
    "UNAVAILABLE",
    "BaseConnector",
    "ConnectorError",
    "ConnectorResult",
    "ProviderInfo",
    "SearchRequest",
    "registry",
    "get_connector",
    "provider_infos",
]
