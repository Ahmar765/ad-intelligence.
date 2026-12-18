"""Meta Ad Library connector.

Discovery uses the existing, already working Chromium session that reads Meta's
own ``search_ads`` GraphQL response. Verification reads the official ad detail
page. Nothing here bypasses authentication, CAPTCHAs or rate limits.
"""
from __future__ import annotations

from typing import Optional

from ..parser import domain_of
from .base import AVAILABLE, UNAVAILABLE, BaseConnector, ConnectorError, ConnectorResult, SearchRequest


class MetaAdsConnector(BaseConnector):
    provider_id = "meta"
    name = "Meta Ad Library"
    kind = "ads"
    access_method = "Chromium session reading Meta's own Ad Library GraphQL response"
    docs_url = "https://www.facebook.com/ads/library/"
    capabilities = ("keyword_search", "advertiser_search", "country", "pagination",
                    "creative_metadata", "landing_url", "active_status", "direct_verification")
    countries = "All countries available in the Meta Ad Library"
    rate_limit = "One session at a time, humanized 2.0–3.8 s pauses"

    def status(self) -> str:
        try:
            import playwright  # noqa: F401
        except ImportError:
            return UNAVAILABLE
        return AVAILABLE

    def status_note(self) -> str:
        if self.status() != AVAILABLE:
            return "Playwright is not installed, so no Chromium session can be opened."
        return "Reads the official Ad Library through this host's direct connection."

    def search(self, request: SearchRequest) -> ConnectorResult:
        from ..meta_ingestor import IngestionError, MetaAdLibraryIngestor, ProxyPool

        if self.status() != AVAILABLE:
            raise ConnectorError(self.status_note(), "NOT_CONFIGURED")
        result = ConnectorResult(provider=self.provider_id)
        ingestor = MetaAdLibraryIngestor(log=request.say, pool=ProxyPool())
        query = (request.query or "").strip()
        queries = [q.strip()[:160] for q in (request.queries or ()) if str(q).strip()]
        if query and query not in queries:
            queries.insert(0, query)
        if not queries:
            queries = [""]
        countries = request.countries or ["US"]
        targets: list[tuple[str, str, str]] = []
        if request.page_ids:
            for country in countries:
                for page_id in request.page_ids[:5]:
                    targets.append((country, page_id, ""))
        else:
            for country in countries:
                for term in queries:
                    targets.append((country, "", term))

        from concurrent.futures import ThreadPoolExecutor, as_completed

        completed = set(request.completed or ())
        per_target = max(1, int(request.limit or 40))
        seen_ids: set[str] = set()
        pending_targets = []
        for country, page_id, term in targets:
            key = f"meta|{country}|{page_id}|{term}"
            if key in completed:
                request.say(f"[meta] checkpoint: {country} '{term}' already finished; skipped.")
                continue
            pending_targets.append((country, page_id, term, key))

        def harvest_one(item):
            country, page_id, term, key = item
            label = f"{country}" + (f" · page {page_id}" if page_id else f" · '{term}'")
            request.say(f"[meta] reading {label}")
            try:
                outcome = ingestor.harvest(
                    country,
                    query=term,
                    page_id=page_id,
                    limit=per_target,
                    max_seconds=min(900.0, 45.0 + per_target * 1.6),
                )
                return item, label, outcome, None
            except Exception as exc:  # noqa: BLE001 - reported as a provider failure
                return item, label, None, exc

        with ThreadPoolExecutor(max_workers=min(3, max(1, len(pending_targets)))) as pool:
            futures = [pool.submit(harvest_one, item) for item in pending_targets]
            for future in as_completed(futures):
                item, label, outcome, exc = future.result()
                country, page_id, term, key = item
                if exc is not None:
                    from ..meta_ingestor import IngestionError

                    if isinstance(exc, IngestionError):
                        result.errors.append(f"{label}: {exc}")
                        result.response_status = "429" if "429" in str(exc).lower() else "0"
                    else:
                        result.errors.append(f"{label}: {type(exc).__name__}: {exc}")
                        result.response_status = "0"
                    continue
                result.queried += len(outcome.records)
                for raw in outcome.records:
                    normalized = self.normalize_record(raw)
                    if normalized:
                        ad_id = str(normalized.get("source_ad_id") or "")
                        if ad_id in seen_ids:
                            continue
                        seen_ids.add(ad_id)
                        result.records.append(normalized)
                    else:
                        result.invalid += 1
                request.say(f"[meta] {len(outcome.records)} candidate(s) from {label}")
                if request.checkpoint:
                    request.checkpoint(key)
        return result

    def normalize_record(self, raw: dict) -> Optional[dict]:
        ad_id = str(raw.get("ad_archive_id") or "").strip()
        if not ad_id or not ad_id.isdigit():
            return None
        landing = str(raw.get("landing_url") or "")
        platforms = raw.get("publisher_platforms") or raw.get("publisher_platform") or []
        if isinstance(platforms, str):
            platforms = [platforms]
        return {
            "source": self.provider_id,
            "source_ad_id": ad_id,
            "scan_country": str(raw.get("scan_country") or raw.get("country") or "").strip().upper(),
            "advertiser_origin_country": str(raw.get("advertiser_origin_country") or "").strip().upper(),
            "source_url": raw.get("meta_ad_library_url") or f"https://www.facebook.com/ads/library/?id={ad_id}",
            "advertiser": str(raw.get("page_name") or "").strip(),
            "page_id": str(raw.get("page_id") or "").strip(),
            "brand": str(raw.get("page_name") or "").strip(),
            "country": str(raw.get("scan_country") or raw.get("country") or "").upper()[:2],
            "ad_text": str(raw.get("ad_body") or ""),
            "headline": str(raw.get("ad_title") or ""),
            "cta": str(raw.get("cta_text") or ""),
            "landing_url": landing,
            "domain": domain_of(landing) if landing else "",
            "format": str(raw.get("display_format") or raw.get("media_type") or "").upper(),
            "media_url": str(raw.get("media_url") or ""),
            "published_at": str(raw.get("start_date") or ""),
            "publisher_platforms": [str(item) for item in platforms if item],
            "meta_ad_id": ad_id,  # native identity, observed from Meta itself
            "raw": raw,
        }
