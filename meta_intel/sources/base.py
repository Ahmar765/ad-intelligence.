"""Shared connector contract and provider state vocabulary."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

AVAILABLE = "AVAILABLE"
NOT_CONFIGURED = "NOT_CONFIGURED"
APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
UNAVAILABLE = "UNAVAILABLE"

STATUS_LABELS = {
    AVAILABLE: "Available",
    NOT_CONFIGURED: "Not configured",
    APPROVAL_REQUIRED: "Approval required",
    UNAVAILABLE: "Temporarily unavailable",
}

STATUS_TONES = {
    AVAILABLE: "ok",
    NOT_CONFIGURED: "neutral",
    APPROVAL_REQUIRED: "warn",
    UNAVAILABLE: "bad",
}


class ConnectorError(Exception):
    """A provider failure that must be reported, never hidden."""

    def __init__(self, message: str, code: str = "PROVIDER_ERROR", response_status: str = "0") -> None:
        super().__init__(message)
        self.code = code
        self.response_status = response_status


@dataclass
class SearchRequest:
    query: str = ""
    countries: list[str] = field(default_factory=list)
    limit: int = 40
    page_ids: list[str] = field(default_factory=list)
    date_from: str = ""
    date_to: str = ""
    min_days: int = 0
    log: Optional[Callable[[str], None]] = None
    # Multi-target runs can resume: completed target keys are skipped and each
    # new target is checkpointed as soon as it finishes.
    completed: tuple[str, ...] = ()
    checkpoint: Optional[Callable[[str], None]] = None
    queries: tuple[str, ...] = ()

    def say(self, text: str) -> None:
        if self.log:
            try:
                self.log(text)
            except Exception:
                pass


@dataclass
class ConnectorResult:
    provider: str
    records: list[dict] = field(default_factory=list)
    queried: int = 0
    invalid: int = 0
    errors: list[str] = field(default_factory=list)
    response_status: str = "200"
    note: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.records) and not self.errors


@dataclass(frozen=True)
class ProviderInfo:
    provider_id: str
    name: str
    kind: str                 # "ads" or "shop"
    access_method: str
    status: str
    notes: str
    capabilities: tuple[str, ...]
    countries: str
    docs_url: str
    requires_credentials: bool = False
    requires_approval: bool = False
    rate_limit: str = ""
    last_success: str = ""
    last_error: str = ""


class BaseConnector:
    """Contract implemented by every source adapter."""

    provider_id = "base"
    name = "Base"
    kind = "ads"
    access_method = ""
    docs_url = ""
    capabilities: tuple[str, ...] = ()
    countries = "source-specific"
    rate_limit = ""

    def credential_env(self) -> list[str]:
        return []

    def is_available(self) -> bool:
        return self.status() == AVAILABLE

    def status(self) -> str:
        return UNAVAILABLE

    def status_note(self) -> str:
        return ""

    def info(self) -> ProviderInfo:
        status = self.status()
        return ProviderInfo(
            provider_id=self.provider_id,
            name=self.name,
            kind=self.kind,
            access_method=self.access_method,
            status=status,
            notes=self.status_note(),
            capabilities=self.capabilities,
            countries=self.countries,
            docs_url=self.docs_url,
            requires_credentials=bool(self.credential_env()),
            requires_approval=status == APPROVAL_REQUIRED,
            rate_limit=self.rate_limit,
        )

    def validate_configuration(self) -> tuple[bool, str]:
        if self.is_available():
            return True, ""
        return False, self.status_note() or f"{self.name} is not available."

    def search(self, request: SearchRequest) -> ConnectorResult:
        raise ConnectorError(f"{self.name} does not implement discovery.", "NOT_IMPLEMENTED")

    def search_ads(self, request: SearchRequest) -> ConnectorResult:
        """Alias kept for the documented connector contract."""
        return self.search(request)

    def fetch_ad_details(self, source_ad_id: str) -> Optional[dict]:
        return None

    def fetch_next_page(self) -> Optional[dict]:
        return None

    def normalize_record(self, raw: dict) -> Optional[dict]:
        return None

    def get_source_metadata(self) -> dict:
        info = self.info()
        return {
            "provider": info.provider_id,
            "name": info.name,
            "status": info.status,
            "access_method": info.access_method,
            "capabilities": list(info.capabilities),
        }


def require_status(connector: BaseConnector) -> str:
    """The display status for a connector, including configuration detail."""
    return connector.status()
