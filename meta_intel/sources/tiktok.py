"""TikTok Commercial Content Library connector.

TikTok's Commercial Content API requires approved research access and OAuth
credentials. This adapter is fully configured only when those credentials are
present; otherwise the provider is reported as ``NOT_CONFIGURED`` and no request
is attempted. It never bypasses the approval process and never claims bulk
global coverage.
"""
from __future__ import annotations

import os
import time
from typing import Optional

import requests

from ..parser import domain_of
from .base import (
    APPROVAL_REQUIRED,
    AVAILABLE,
    NOT_CONFIGURED,
    BaseConnector,
    ConnectorError,
    ConnectorResult,
    SearchRequest,
)

TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
QUERY_URL = "https://open.tiktokapis.com/v2/research/adlib/ad/query/"
DEFAULT_FIELDS = (
    "ad_id,ad_group_id,advertiser_name,brand_name,ad_text,ad_url,landing_page_url,"
    "ad_format,ad_published_at,country_code"
)


class TikTokAdsConnector(BaseConnector):
    provider_id = "tiktok"
    name = "TikTok Commercial Content Library"
    kind = "ads"
    access_method = "TikTok Commercial Content API (approved research access)"
    docs_url = "https://developers.tiktok.com/products/commercial-content-api/"
    capabilities = ("keyword_search", "advertiser_search", "country", "pagination",
                    "creative_metadata", "landing_url", "published_date")
    countries = "Only countries covered by the approved TikTok research API"
    rate_limit = "Provider documented quota; one request at a time here"

    def credential_env(self) -> list[str]:
        if os.environ.get("TIKTOK_ACCESS_TOKEN", "").strip():
            return []
        return ["TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET"]

    def _has_credentials(self) -> bool:
        if os.environ.get("TIKTOK_ACCESS_TOKEN", "").strip():
            return True
        return bool(os.environ.get("TIKTOK_CLIENT_KEY", "").strip()
                    and os.environ.get("TIKTOK_CLIENT_SECRET", "").strip())

    def status(self) -> str:
        if not self._has_credentials():
            return NOT_CONFIGURED
        return AVAILABLE

    def status_note(self) -> str:
        if not self._has_credentials():
            return ("Requires TikTok Commercial Content API research approval plus "
                    "TIKTOK_CLIENT_KEY/TIKTOK_CLIENT_SECRET (or TIKTOK_ACCESS_TOKEN).")
        return "Credentials present; requests still depend on TikTok approval and quota."

    # ---------------------------------------------------------------- auth
    def _token(self) -> str:
        token = os.environ.get("TIKTOK_ACCESS_TOKEN", "").strip()
        if token:
            return token
        try:
            response = requests.post(
                TOKEN_URL,
                data={
                    "client_key": os.environ["TIKTOK_CLIENT_KEY"].strip(),
                    "client_secret": os.environ["TIKTOK_CLIENT_SECRET"].strip(),
                    "grant_type": "client_credentials",
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=20,
            )
        except requests.RequestException as exc:
            raise ConnectorError(f"TikTok token request failed: {exc}", "NETWORK", "0") from exc
        if response.status_code in (401, 403):
            raise ConnectorError("TikTok rejected the research credentials; approval is required.",
                                 APPROVAL_REQUIRED, str(response.status_code))
        if response.status_code == 429:
            raise ConnectorError("TikTok rate limit reached.", "RATE_LIMITED", "429")
        if response.status_code >= 400:
            raise ConnectorError(f"TikTok token endpoint returned HTTP {response.status_code}.",
                                 "PROVIDER_ERROR", str(response.status_code))
        payload = response.json() if response.content else {}
        token = str((payload.get("access_token") if isinstance(payload, dict) else "") or "")
        if not token:
            raise ConnectorError("TikTok returned no access token.", "PROVIDER_ERROR", str(response.status_code))
        return token

    # ---------------------------------------------------------------- search
    def search(self, request: SearchRequest) -> ConnectorResult:
        if not self._has_credentials():
            raise ConnectorError(self.status_note(), NOT_CONFIGURED, "0")
        result = ConnectorResult(provider=self.provider_id)
        token = self._token()
        fields = os.environ.get("TIKTOK_AD_FIELDS", DEFAULT_FIELDS)
        remaining = max(1, int(request.limit or 25))
        search_id = ""
        country = (request.countries or ["US"])[0]
        while remaining > 0:
            body: dict = {
                "query": (request.query or request.page_ids[0] if request.page_ids else request.query or ""),
                "max_count": min(50, remaining),
                "fields": fields,
            }
            if country:
                body["country_code"] = country
            if request.date_from or request.date_to:
                date_range = {}
                if request.date_from:
                    date_range["min"] = request.date_from
                if request.date_to:
                    date_range["max"] = request.date_to
                body["ad_published_date_range"] = date_range
            if search_id:
                body["search_id"] = search_id
            try:
                response = requests.post(
                    QUERY_URL,
                    json=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    timeout=40,
                )
            except requests.RequestException as exc:
                raise ConnectorError(f"TikTok request failed: {exc}", "NETWORK", "0") from exc
            if response.status_code == 429:
                raise ConnectorError("TikTok rate limit reached; retry later.", "RATE_LIMITED", "429")
            if response.status_code in (401, 403):
                raise ConnectorError("TikTok research access is not approved for these credentials.",
                                     APPROVAL_REQUIRED, str(response.status_code))
            if response.status_code >= 400:
                result.errors.append(f"TikTok returned HTTP {response.status_code}: {response.text[:200]}")
                result.response_status = str(response.status_code)
                break
            payload = response.json() if response.content else {}
            data = payload.get("data") if isinstance(payload, dict) else {}
            ads = []
            if isinstance(data, dict):
                ads = data.get("ads") or data.get("materials") or []
            if not isinstance(ads, list):
                ads = []
            result.queried += len(ads)
            for raw in ads:
                normalized = self.normalize_record(raw)
                if normalized:
                    result.records.append(normalized)
                else:
                    result.invalid += 1
            remaining = request.limit - len(result.records)
            next_id = ""
            if isinstance(data, dict):
                pagination = data.get("pagination") or {}
                next_id = str(pagination.get("search_id") or pagination.get("cursor") or "")
            if not ads or not next_id or next_id == search_id:
                break
            search_id = next_id
            time.sleep(1.0)
        result.note = ("TikTok coverage depends on the approved research quota and the countries "
                       "the API returns; it is not unrestricted bulk access.")
        return result

    def normalize_record(self, raw: dict) -> Optional[dict]:
        if not isinstance(raw, dict):
            return None
        ad_id = str(raw.get("ad_id") or raw.get("id") or "").strip()
        if not ad_id:
            return None
        landing = str(raw.get("landing_page_url") or raw.get("ad_url") or "")
        video = raw.get("video_info") if isinstance(raw.get("video_info"), dict) else {}
        media = ""
        if isinstance(video, dict):
            media = str(video.get("video_url") or video.get("cover_url") or "")
        if not media:
            urls = raw.get("image_urls") or raw.get("image_url") or ""
            if isinstance(urls, list) and urls:
                media = str(urls[0])
            elif isinstance(urls, str):
                media = urls
        advertiser = str(raw.get("advertiser_name") or raw.get("brand_name") or "").strip()
        return {
            "source": self.provider_id,
            "source_ad_id": ad_id,
            "source_url": str(raw.get("ad_url") or f"https://library.tiktok.com/ads/detail/?ad_id={ad_id}"),
            "advertiser": advertiser,
            "page_id": "",
            "brand": str(raw.get("brand_name") or advertiser),
            "country": str(raw.get("country_code") or raw.get("country") or "").upper()[:2],
            "ad_text": str(raw.get("ad_text") or raw.get("ad_title") or ""),
            "headline": str(raw.get("ad_title") or ""),
            "cta": str(raw.get("call_to_action") or ""),
            "landing_url": landing,
            "domain": domain_of(landing) if landing else "",
            "format": str(raw.get("ad_format") or "").upper(),
            "media_url": media,
            "published_at": str(raw.get("ad_published_at") or ""),
            "publisher_platforms": ["tiktok"],
            "meta_ad_id": "",  # never fabricated; only a Meta lookup may fill this
            "raw": raw,
        }
