"""Zero-credential public ad transparency connectors.

Google Ads Transparency Center and TikTok's public ad library expose their
search results to an ordinary browser. This module reads only those public
surfaces, with a normal Chromium session, and never asks for a login, a cookie
or an API key. The configured proxy is a transport only.

Every record keeps the provider that produced it. A public record is a
candidate, never a Meta-verified advertisement: Stage 2 must still find direct
Meta Ad Library evidence before ``META_VERIFIED`` is granted.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable, Optional
from urllib.parse import quote

from ..parser import domain_of
from .base import AVAILABLE, UNAVAILABLE, BaseConnector, ConnectorError, ConnectorResult, SearchRequest

_JSON_HINTS = ("/api/", "graphql", "search", "advertiser", "creative", "ads")
_ADVERTISER_KEYS = (
    "advertiser_name", "advertiserName", "advertiser", "brand_name", "brandName",
    "page_name", "pageName", "brand", "advertiser_display_name",
)
_ID_KEYS = ("ad_id", "adId", "creative_id", "creativeId", "ad_archive_id", "id")
_TEXT_KEYS = ("ad_text", "adText", "ad_body", "body", "text", "creative_text",
              "creativeText", "description")
_HEADLINE_KEYS = ("headline", "title", "ad_title", "adTitle", "name")
_LANDING_KEYS = ("landing_page_url", "landingPageUrl", "destination_url", "destinationUrl",
                 "click_url", "clickUrl", "url", "link_url", "linkUrl")
_MEDIA_KEYS = ("image_url", "imageUrl", "thumbnail_url", "thumbnailUrl", "video_url",
               "videoUrl", "media_url", "mediaUrl", "cover_url", "coverUrl")
_DATE_KEYS = ("first_shown", "firstShown", "ad_published_at", "published_at", "publishedAt",
              "start_date", "startDate", "last_shown", "lastShown")

def _first(data: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return ""

def _walk(payload: Any, depth: int = 0):
    """Yield dictionaries from a JSON tree, bounded in depth."""
    if depth > 9:
        return
    if isinstance(payload, dict):
        yield payload
        for value in payload.values():
            yield from _walk(value, depth + 1)
    elif isinstance(payload, list):
        for item in payload[:800]:
            yield from _walk(item, depth + 1)

class PublicSurfaceConnector(BaseConnector):
    """Read a public transparency site through Chromium and its own XHR."""

    provider_id = "public"
    name = "Public surface"
    kind = "ads"
    access_method = ""
    docs_url = ""
    capabilities = ("keyword_search", "country", "creative_metadata", "landing_url", "zero_credentials")
    countries = "Portal coverage"
    rate_limit = "One public page at a time, bounded pause between pages"
    source_label = ""
    home_url = ""
    search_url = ""
    response_hint = ""
    dom_selector = ""
    dom_id_pattern = r"$^"

    def status(self) -> str:
        try:
            import playwright  # noqa: F401
        except ImportError:
            return UNAVAILABLE
        return AVAILABLE

    def status_note(self) -> str:
        if self.status() != AVAILABLE:
            return "Playwright is not installed, so no public browser session can open."
        return ("Public, zero-credential surface. Read through this host's own browser session; "
                "no login, cookie or API key is used.")

    def _url(self, country: str, query: str) -> str:
        template = self.search_url or self.home_url
        return template.format(country=quote(country or "US"), query=quote(query or ""))

    def _prepare(self, page, request: SearchRequest, country: str) -> None:
        """A provider may type the query when the URL does not carry it."""
        return None

    def _extract(self, payload: Any, country: str) -> list[dict]:
        records: list[dict] = []
        for node in _walk(payload):
            advertiser = _first(node, _ADVERTISER_KEYS)
            raw_id = _first(node, _ID_KEYS)
            if not advertiser or not raw_id:
                continue
            if len(advertiser) > 300 or len(raw_id) > 120:
                continue
            if not re.search(r"[A-Za-z]", advertiser):
                continue
            landing = _first(node, _LANDING_KEYS)
            if landing and not landing.startswith(("http://", "https://")):
                landing = ""
            records.append({
                "source": self.provider_id,
                "source_ad_id": raw_id,
                "source_url": self._source_url(raw_id),
                "advertiser": advertiser,
                "page_id": "",
                "brand": advertiser,
                "country": (country or "US").upper()[:2],
                "ad_text": _first(node, _TEXT_KEYS)[:4000],
                "headline": _first(node, _HEADLINE_KEYS)[:300],
                "cta": "",
                "landing_url": landing,
                "domain": domain_of(landing) if landing else "",
                "format": "",
                "media_url": _first(node, _MEDIA_KEYS),
                "published_at": _first(node, _DATE_KEYS)[:40],
                "publisher_platforms": [self.platform],
                "meta_ad_id": "",
                "discovery_source": self.source_label,
                "raw": {"public_surface": self.provider_id},
            })
        return records

    @property
    def platform(self) -> str:
        return self.provider_id

    def _source_url(self, ad_id: str) -> str:
        return self.home_url

    def search(self, request: SearchRequest) -> ConnectorResult:
        if self.status() != AVAILABLE:
            raise ConnectorError(self.status_note(), "NOT_CONFIGURED", "0")
        from playwright.sync_api import sync_playwright

        from ..meta_ingestor import ProxyPool

        result = ConnectorResult(provider=self.provider_id)
        captures: list[Any] = []
        seen: set[str] = set()

        def on_response(response) -> None:
            try:
                content_type = (response.headers or {}).get("content-type", "")
                url = response.url.lower()
                if "json" not in content_type and not any(hint in url for hint in _JSON_HINTS):
                    return
                if len(captures) >= 60:
                    return
                text = response.text()
                if not text or len(text) > 8_000_000:
                    return
                key = f"{response.url}|{len(text)}"
                if key in seen:
                    return
                seen.add(key)
                payload = json.loads(text)
                if isinstance(payload, (dict, list)):
                    captures.append(payload)
            except Exception:
                return

        proxy = ProxyPool().next()
        browser = None
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"],
                )
                context = browser.new_context(
                    viewport={"width": 1440, "height": 960},
                    locale="en-US",
                    user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"),
                    proxy=proxy or None,
                )
                context.set_default_timeout(60_000)
                page = context.new_page()
                page.on("response", on_response)
                for country in (request.countries or ["US"])[:3]:
                    url = self._url(country, request.query or "")
                    request.say(f"[{self.provider_id}] reading public surface for "
                                f"'{request.query or 'all'}' in {country}")
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    except Exception as exc:
                        result.errors.append(f"{country}: public page did not load ({type(exc).__name__}).")
                        continue
                    try:
                        self._prepare(page, request, country)
                    except Exception as exc:
                        request.say(f"[{self.provider_id}] query entry skipped ({type(exc).__name__}).")
                    page.wait_for_timeout(3_000)
                    request.say(f"[{self.provider_id}] captured {len(captures)} JSON response(s).")
                    if os.environ.get("META_PUBLIC_DEBUG"):
                        anchors = page.eval_on_selector_all(
                            self.dom_selector or "a", "els => els.map(e => e.href).slice(0, 8)")
                        request.say(f"[{self.provider_id}] URL {page.url} anchors {anchors}")
                    for _ in range(3):
                        try:
                            page.mouse.wheel(0, 1600)
                            page.wait_for_timeout(900)
                        except Exception:
                            break
                    refused = any("check not pass" in json.dumps(item, ensure_ascii=False)[:2000].lower()
                                  or '"status_code": 1002' in json.dumps(item)[:2000]
                                  for item in captures)
                    for payload in captures:
                        for record in self._extract(payload, country):
                            result.queried += 1
                            if len(result.records) < max(1, int(request.limit or 40)):
                                result.records.append(record)
                    if len(result.records) < max(1, int(request.limit or 40)):
                        for record in self._extract_dom(page, country):
                            result.queried += 1
                            if len(result.records) < max(1, int(request.limit or 40)):
                                result.records.append(record)
                    captures.clear()
                    if refused:
                        result.errors.append(
                            f"{country}: the public portal refused the browser session with an "
                            "anti-bot check. No record is invented; add a proxy transport or use the "
                            "official provider API.")
                    elif self._blocked(page):
                        result.errors.append(f"{country}: the public portal asks for a human check.")
                    if len(result.records) >= int(request.limit or 40):
                        break
                    time.sleep(1.2)
                context.close()
        except ConnectorError:
            raise
        except Exception as exc:
            raise ConnectorError(f"Public surface failed: {type(exc).__name__}: {exc}",
                                 "PROVIDER_ERROR", "0") from exc
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass

        unique: list[dict] = []
        seen_ids: set[str] = set()
        for record in result.records:
            key = str(record.get("source_ad_id"))
            if key in seen_ids:
                continue
            seen_ids.add(key)
            unique.append(record)
        result.records = unique
        if not result.records and not result.errors:
            result.errors.append(
                f"{self.name} loaded but returned no readable public record for this query. "
                "Nothing is invented.")
        result.note = ("Public transparency surface, zero credentials. These are discovery candidates; "
                       "only Stage 2 Meta evidence can grant META_VERIFIED.")
        request.say(f"[{self.provider_id}] {len(result.records)} public candidate(s).")
        return result

    def _extract_dom(self, page, country: str) -> list[dict]:
        selector = self.dom_selector
        if not selector:
            return []
        try:
            rows = page.eval_on_selector_all(
                selector,
                "els => els.map(e => ({href: e.href || '', text: (e.textContent || '').trim()}))")
        except Exception:
            return []
        records = []
        for row in rows or []:
            href = str(row.get("href") or "")
            text = str(row.get("text") or "").strip()
            match = re.search(self.dom_id_pattern, href)
            if not match or not text or len(text) > 300:
                continue
            advertiser = text.split("\n")[0].strip() or text
            records.append({
                "source": self.provider_id, "source_ad_id": match.group(1),
                "source_url": href, "advertiser": advertiser, "page_id": "", "brand": advertiser,
                "country": (country or "US").upper()[:2], "ad_text": "", "headline": "",
                "cta": "", "landing_url": "", "domain": "", "format": "", "media_url": "",
                "published_at": "", "publisher_platforms": [self.platform], "meta_ad_id": "",
                "discovery_source": self.source_label,
                "raw": {"public_surface": self.provider_id, "dom": True},
            })
        return records

    @staticmethod
    def _blocked(page) -> bool:
        try:
            text = page.inner_text("body")[:4000].lower()
        except Exception:
            return False
        return any(marker in text for marker in
                   ("unusual traffic", "not a robot", "captcha", "verify you are human",
                    "something went wrong", "access denied"))

class GoogleAdsTransparencyConnector(PublicSurfaceConnector):
    provider_id = "google_ads"
    name = "Google Ads Transparency Center"
    access_method = "Public transparency portal read through Chromium and its own XHR responses"
    docs_url = "https://adstransparency.google.com/"
    home_url = "https://adstransparency.google.com/"
    search_url = "https://adstransparency.google.com/search?region={country}&query={query}"
    source_label = "google_ads_transparency"
    countries = "Regions published by the Transparency Center"
    rate_limit = "Public portal; one query at a time"
    dom_selector = "a[href*='/advertiser/']"
    dom_id_pattern = r"/advertiser/(AR\d+)"

    @property
    def platform(self) -> str:
        return "google"

    def _source_url(self, ad_id: str) -> str:
        return f"https://adstransparency.google.com/advertiser/{quote(ad_id)}?region=anywhere"

    def _prepare(self, page, request: SearchRequest, country: str) -> None:
        """Type the query, then open the full result page."""
        if not request.query or "/search" in page.url:
            return
        typed = False
        for selector in ("input[type='search']", "input[placeholder*='Search']",
                         "input[placeholder*='search']", "input[type='text']"):
            try:
                field = page.locator(selector).first
                if field.count() == 0:
                    continue
                field.click(timeout=2_500)
                field.fill(request.query, timeout=2_500)
                page.keyboard.press("Enter")
                page.wait_for_timeout(2_000)
                typed = True
                break
            except Exception:
                continue
        if not typed:
            return
        for label in ("See more results", "See all results"):
            try:
                link = page.get_by_text(label, exact=False).first
                if link.count() == 0:
                    continue
                link.click(timeout=3_000)
                page.wait_for_timeout(2_500)
                return
            except Exception:
                continue

    def _extract(self, payload: Any, country: str) -> list[dict]:
        records = super()._extract(payload, country)
        top = payload.get("1") if isinstance(payload, dict) else None
        if isinstance(top, list):
            for item in top[:400]:
                entry = item.get("1") if isinstance(item, dict) else None
                if not isinstance(entry, dict):
                    continue
                name = _first(entry, ("1",))
                advertiser_id = _first(entry, ("2",))
                if not name or not str(advertiser_id).startswith(("AR", "CR")):
                    continue
                if not re.search(r"[A-Za-z]", name):
                    continue
                records.append({
                    "source": self.provider_id, "source_ad_id": str(advertiser_id),
                    "source_url": self._source_url(str(advertiser_id)),
                    "advertiser": name, "page_id": "", "brand": name,
                    "country": _first(entry, ("3",)) or (country or "US"),
                    "ad_text": "", "headline": "", "cta": "", "landing_url": "",
                    "domain": "", "format": "", "media_url": "", "published_at": "",
                    "publisher_platforms": ["google"], "meta_ad_id": "",
                    "discovery_source": self.source_label,
                    "raw": {"public_surface": self.provider_id, "advertiser_id": str(advertiser_id)},
                })
        return records

class TikTokPublicAdsConnector(PublicSurfaceConnector):
    provider_id = "tiktok_public_ads"
    name = "TikTok Public Ad Library"
    access_method = "Public TikTok ad library read through Chromium and its own XHR responses"
    docs_url = "https://library.tiktok.com/ads"
    home_url = "https://library.tiktok.com/ads"
    search_url = "https://library.tiktok.com/ads?region={country}&q={query}"
    source_label = "tiktok_public_ads"
    countries = "Regions published by the TikTok public ad library"
    rate_limit = "Public library; one query at a time"

    @property
    def platform(self) -> str:
        return "tiktok"

    def _source_url(self, ad_id: str) -> str:
        return f"https://library.tiktok.com/ads/detail/?ad_id={quote(ad_id)}"

    def _prepare(self, page, request: SearchRequest, country: str) -> None:
        if not request.query:
            return
        for selector in ("input[type='search']", "input[placeholder*='Search']",
                         "input[placeholder*='search']", "input[type='text']"):
            try:
                field = page.locator(selector).first
                if field.count() == 0:
                    continue
                field.evaluate(
                    "(el, value) => { el.focus(); el.value = value;"
                    " el.dispatchEvent(new Event('input', {bubbles: true}));"
                    " el.dispatchEvent(new Event('change', {bubbles: true})); }",
                    request.query)
                page.keyboard.press("Enter")
                page.wait_for_timeout(2_500)
                for label in ("Search",):
                    try:
                        button = page.get_by_role("button", name=label, exact=True).first
                        if button.count():
                            button.click(force=True, timeout=2_500)
                            page.wait_for_timeout(2_000)
                            break
                    except Exception:
                        continue
                return
            except Exception:
                continue

class PinterestPublicAdsConnector(PublicSurfaceConnector):
    provider_id = "pinterest"
    name = "Pinterest Public Ads"
    access_method = "Public Pinterest ad surface read through Chromium and its own XHR responses"
    docs_url = "https://www.pinterest.com/"
    home_url = "https://www.pinterest.com/"
    search_url = "https://www.pinterest.com/search/pins/?q={query}"
    source_label = "pinterest_public_ads"
    countries = "Regions published by Pinterest"
    rate_limit = "Public surface; one query at a time"

    @property
    def platform(self) -> str:
        return "pinterest"

    def _source_url(self, ad_id: str) -> str:
        return f"https://www.pinterest.com/pin/{ad_id}/"
