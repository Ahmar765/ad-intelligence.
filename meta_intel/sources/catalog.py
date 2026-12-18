"""Provider registry.

Only providers with a legitimate, documented free acquisition path can ever
report ``AVAILABLE``. The others are registered with an explicit blocking state
so the UI tells the operator the truth.
"""
from __future__ import annotations

from .base import (
    APPROVAL_REQUIRED,
    NOT_CONFIGURED,
    BaseConnector,
    ProviderInfo,
)
from .meta import MetaAdsConnector
from .public_web import (GoogleAdsTransparencyConnector, PinterestPublicAdsConnector,
                         TikTokPublicAdsConnector)
from .tiktok import TikTokAdsConnector


class _GatedConnector(BaseConnector):
    """A provider documented as not openly accessible for bulk discovery."""

    provider_id = "gated"
    name = "Gated source"
    kind = "ads"
    access_method = ""
    docs_url = ""
    capabilities: tuple[str, ...] = ()
    gates: tuple[str, ...] = ()
    note = ""
    countries = ""

    def status(self) -> str:
        return APPROVAL_REQUIRED

    def status_note(self) -> str:
        return self.note

    def search(self, request):  # pragma: no cover - never called while gated
        from .base import ConnectorError

        raise ConnectorError(self.note, APPROVAL_REQUIRED, "0")


class TikTokShopConnector(_GatedConnector):
    provider_id = "tiktok_shop"
    name = "TikTok Shop catalog"
    kind = "shop"
    access_method = "TikTok Shop partner API (approval + merchant authorization)"
    docs_url = "https://partner.tiktokshop.com/"
    capabilities = ("catalog_metadata",)
    countries = "Shop markets"
    note = ("Shop catalog access needs partner approval and merchant authorization. Product "
            "listings are not advertisements and are never counted as discovered ads.")


_CONNECTORS: dict[str, BaseConnector] = {
    connector.provider_id: connector
    for connector in (
        MetaAdsConnector(),
        TikTokAdsConnector(),
        GoogleAdsTransparencyConnector(),
        TikTokPublicAdsConnector(),
        PinterestPublicAdsConnector(),
        TikTokShopConnector(),
    )
}


def registry() -> dict[str, BaseConnector]:
    return dict(_CONNECTORS)


def get_connector(provider_id: str) -> BaseConnector | None:
    return _CONNECTORS.get(str(provider_id or "").strip().lower())


def provider_infos() -> list[ProviderInfo]:
    return [connector.info() for connector in _CONNECTORS.values()]
