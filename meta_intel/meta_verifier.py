"""Continuous native re-verification against Meta's Ad Library.

The ingestion step already stores Meta's own proof. This worker keeps that
proof current: it reopens each stored ``ad_archive_id`` on the official Ad
Library detail page and marks campaigns that Meta no longer lists as active as
``ENDED``. Only a definite native signal changes a row; an unreadable page
leaves the previous proof untouched.
"""
from __future__ import annotations

import datetime as dt
import os
import random
import re
import time
from typing import Callable, Iterable, Optional

from .config import (
    DIRECT_STATUS,
    ENDED_STATUS,
    META_BASE_URL,
    NAV_TIMEOUT_MS,
    VERIFY_MAX_AGE_HOURS,
    proxy_urls,
)
from .meta_ingestor import ProxyPool
from .parser import ad_library_url

ENDED_MARKERS = (
    "this ad is no longer active",
    "this ad is no longer running",
    "this ad has ended",
    "that ad is no longer active",
    "ad was stopped",
    "this ad was removed",
    "no longer active",
)
ACTIVE_BADGE_RE = re.compile(r"(?mi)^\s*active\s*$")
NOT_FOUND_STATUS = "NOT_FOUND_IN_SOURCE"
# The ad page loaded, but Meta states the creative is not available. This is a
# source answer, not a network failure, so it is recorded distinctly.
NOT_FOUND_MARKERS = (
    "this content isn't available",
    "this content is not available",
    "the link you followed may be broken",
    "this page isn't available",
    "content not found",
    "ad not found",
)


def classify_verification_text(text: str) -> Optional[str]:
    """DIRECT_META_VERIFIED / ENDED from an ad detail page, or None."""
    low = str(text or "").lower()
    if not low.strip():
        return None
    for marker in ENDED_MARKERS:
        if marker in low:
            return ENDED_STATUS
    if ACTIVE_BADGE_RE.search(text or ""):
        return DIRECT_STATUS
    if "library id" in low and "started running" in low:
        return DIRECT_STATUS
    return None


def days_from_start(start_date: str, ended: bool = False) -> Optional[int]:
    try:
        start = dt.date.fromisoformat(str(start_date)[:10])
    except (TypeError, ValueError):
        return None
    today = dt.date.today()
    return max(0, (today - start).days + 1) if not ended else None


class MetaAdVerifier:
    def __init__(self, log: Optional[Callable[[str], None]] = None,
                 pool: Optional[ProxyPool] = None,
                 headless: bool = True,
                 delay_range: tuple[float, float] = (1.4, 2.9)):
        self.log = log or (lambda _m: None)
        self.pool = pool or ProxyPool(proxy_urls())
        self.headless = headless
        self.delay_range = delay_range

    def verify_ads(self, ads: Iterable[dict], max_seconds_each: float = 25.0) -> list[dict]:
        """Re-check stored ads on Meta; returns only definite outcomes."""
        items = [ad for ad in ads if str(ad.get("ad_archive_id") or "").strip()]
        if not items:
            return []
        from playwright.sync_api import sync_playwright

        results: list[dict] = []
        browser = None
        context = None
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    headless=self.headless,
                    args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"]
                    + (["--no-sandbox"] if os.name != "nt" and os.geteuid() == 0 else []),
                )
                context = browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    locale="en-US",
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
                    ),
                    proxy=self.pool.next() or None,
                )
                context.set_default_timeout(NAV_TIMEOUT_MS)
                page = context.new_page()
                page.route(
                    "**/*",
                    lambda route: route.abort()
                    if route.request.resource_type in ("image", "media", "font", "stylesheet")
                    else route.continue_(),
                )
                for ad in items:
                    ad_id = str(ad["ad_archive_id"])
                    url = ad_detail_url(ad_id, ad.get("country") or "")
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                        page.wait_for_timeout(int(max(1.0, max_seconds_each * 0.25) * 1000))
                        text = page.inner_text("body")
                    except Exception as exc:  # unreadable -> keep the previous proof
                        self.log(f"[verify] {ad_id}: unreadable ({type(exc).__name__})")
                        continue
                    facts = parse_ad_page(text, ad_id)
                    status = facts.get("status")
                    if not status:
                        lowered = text.lower()
                        if any(marker in lowered for marker in NOT_FOUND_MARKERS):
                            results.append({"ad_archive_id": ad_id, "status": NOT_FOUND_STATUS})
                            self.log(f"[verify] {ad_id}: source reports no matching ad")
                        else:
                            self.log(f"[verify] {ad_id}: no native status found; left unchanged")
                    else:
                        outcome = {"ad_archive_id": ad_id, "status": status,
                                   "start_date": facts.get("start_date") or ""}
                        if status == DIRECT_STATUS:
                            days = days_from_start(facts.get("start_date") or ad.get("start_date") or "")
                            if days is not None:
                                outcome["days_active"] = days
                        results.append(outcome)
                        self.log(f"[verify] {ad_id}: {status}")
                    time.sleep(random.uniform(*self.delay_range))
        finally:
            try:
                if context:
                    context.close()
                if browser:
                    browser.close()
            except Exception:
                pass
        return results


# ---------------------------------------------------------------- stage 2
# Stage 2 reads every scraped candidate on Meta's own ad detail page and writes
# the proof back to the candidate. One browser, bounded concurrency.
# Meta renders the launch date as "3 Nov 2026" or "Nov 3, 2026".
STARTED_RE = re.compile(
    r"(?is)started running on\s+(\d{1,2}\s+[A-Za-z]{3,9}\.?,?\s+\d{4}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})")
LIBRARY_ID_RE = re.compile(r"(?is)library\s*id\W{0,3}(\d{6,})")
PAGE_NAME_RE = re.compile(r"(?is)\bpage\b[^\n]{0,40}\n([^\n]{2,80})\n")
VERIFY_CONCURRENCY = int(os.environ.get("META_INTEL_VERIFY_CONCURRENCY") or 20)


def _parse_start_date(raw: str) -> str:
    text = re.sub(r"\s+", " ", str(raw or "").replace(".", "").replace(",", " ").strip())
    for pattern in ("%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y"):
        try:
            return dt.datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            continue
    return ""


def detail_facts(text: str) -> dict:
    """Read launch date and library id from the official detail page text."""
    facts = {"start_date": "", "library_id": ""}
    match = STARTED_RE.search(text or "")
    if match:
        facts["start_date"] = _parse_start_date(match.group(1))
    match = LIBRARY_ID_RE.search(text or "")
    if match:
        facts["library_id"] = match.group(1)
    return facts


def ad_detail_url(ad_archive_id: str, country: str = "") -> str:
    """The official detail page for one ad, scoped to the ad's country.

    Without ``country`` Meta falls back to the viewer's guessed country and can
    answer "no ads match", so the country the ad was found in is passed through.
    """
    url = ad_library_url(str(ad_archive_id))
    code = str(country or "").strip().upper()[:2]
    return f"{url}&country={code}" if len(code) == 2 else url


def parse_ad_page(text: str, ad_archive_id: str) -> dict:
    """Read the status of *this* library id from a page that lists many ads.

    An ``?id=`` page shows the advertiser's other ads too, so a bare "Active"
    anywhere on the page proves nothing. The status line that belongs to the
    requested library id is the only accepted evidence.
    """
    ad_id = str(ad_archive_id or "")
    lines = [re.sub(r"\s+", " ", line).strip() for line in str(text or "").splitlines()]
    needle = f"libraryid:{ad_id}".lower()
    for index, line in enumerate(lines):
        squeezed = line.replace(" ", "").lower()
        position = squeezed.find(needle)
        if position < 0:
            continue
        prefix = line[:position].strip()
        neighbour = " ".join(item for item in lines[max(0, index - 2):index] if item)
        context = f"{prefix} {neighbour}".lower()
        status: Optional[str] = None
        if "no longer active" in context or "inactive" in context or "ended" in context:
            status = ENDED_STATUS
        elif re.search(r"\bactive\b", context):
            status = DIRECT_STATUS
        window = " ".join(lines[index:index + 3])
        match = STARTED_RE.search(window)
        return {"status": status, "library_id": ad_id,
                "start_date": _parse_start_date(match.group(1)) if match else "",
                "found": True}
    return {"status": None, "library_id": ad_id, "start_date": "", "found": False}


async def _read_detail(context, item: dict, log: Callable[[str], None]) -> dict:
    """One ad detail read. Returns a definite outcome or an error label."""
    ad_id = str(item.get("ad_archive_id") or "")
    started = time.monotonic()
    page = await context.new_page()
    text = ""
    try:
        await page.goto(ad_detail_url(ad_id, item.get("country") or ""),
                        wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        # The page renders the advertiser list first; wait for this exact id.
        for _attempt in range(12):
            await page.wait_for_timeout(600)
            try:
                text = await page.inner_text("body")
            except Exception:
                text = ""
            if f"Library ID: {ad_id}" in text:
                break
    except Exception as exc:  # unreadable page: no proof, retryable
        await page.close()
        return {"ad_archive_id": ad_id, "status": "ERROR",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                "latency_ms": int((time.monotonic() - started) * 1000)}
    await page.close()
    latency = int((time.monotonic() - started) * 1000)
    facts = parse_ad_page(text, ad_id)
    status = facts.get("status")
    if not status:
        lowered = (text or "").lower()
        if any(marker in lowered for marker in NOT_FOUND_MARKERS):
            status = NOT_FOUND_STATUS
        elif facts.get("found"):
            status = "UNREADABLE"
        else:
            status = "UNREADABLE"
    result = {"ad_archive_id": ad_id, "status": status, "latency_ms": latency,
              "start_date": facts.get("start_date") or "", "library_id": ad_id,
              "text_chars": len(text or "")}
    if status == DIRECT_STATUS:
        days = days_from_start(facts.get("start_date") or item.get("start_date") or "")
        result["days_active"] = days
    log(f"[verify] {ad_id}: {status}" + (f" · started {facts['start_date']}" if facts.get("start_date") else ""))
    return result


async def _httpx_read_all(items: list[dict], concurrency: int, log: Callable[[str], None],
                          proxy: str = "") -> dict[str, dict]:
    """First-pass lightweight read through the residential proxy.

    Meta's challenge page is expected for some requests; those items are marked
    ``NEEDS_BROWSER`` and retried with Playwright by the caller.
    """
    import asyncio

    import httpx

    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: dict[str, dict] = {}
    headers = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"),
               "Accept-Language": "en-US,en;q=0.9"}
    client_kwargs = {"timeout": 20.0, "follow_redirects": True, "headers": headers}
    if proxy:
        client_kwargs["proxy"] = proxy

    async with httpx.AsyncClient(**client_kwargs) as client:
        async def one(item: dict) -> None:
            ad_id = str(item.get("ad_archive_id") or "")
            started = time.monotonic()
            async with semaphore:
                text = ""
                status_code = 0
                try:
                    response = await client.get(ad_detail_url(ad_id, item.get("country") or ""))
                    status_code = int(response.status_code or 0)
                    text = response.text or ""
                except Exception as exc:  # noqa: BLE001 - fallback to browser
                    results[ad_id] = {"ad_archive_id": ad_id, "status": "NEEDS_BROWSER",
                                      "error": f"{type(exc).__name__}: {exc}"[:200],
                                      "latency_ms": int((time.monotonic() - started) * 1000)}
                    return
                facts = parse_ad_page(text, ad_id)
                status = facts.get("status")
                if not status:
                    lowered = (text or "").lower()
                    if any(marker in lowered for marker in NOT_FOUND_MARKERS):
                        status = NOT_FOUND_STATUS
                    else:
                        status = "NEEDS_BROWSER"
                result = {"ad_archive_id": ad_id, "status": status,
                          "latency_ms": int((time.monotonic() - started) * 1000),
                          "start_date": facts.get("start_date") or "",
                          "library_id": ad_id, "text_chars": len(text or "")}
                if status == DIRECT_STATUS:
                    days = days_from_start(facts.get("start_date") or item.get("start_date") or "")
                    result["days_active"] = days
                results[ad_id] = result
                log(f"[verify-httpx] {ad_id}: {status}")

        await asyncio.gather(*(one(item) for item in items))
    return results


async def _read_all(items: list[dict], concurrency: int, log: Callable[[str], None]) -> dict[str, dict]:
    import asyncio

    from playwright.async_api import async_playwright

    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: dict[str, dict] = {}

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage",
                  "--no-first-run", "--no-default-browser-check"]
            + (["--no-sandbox"] if os.name != "nt" and os.geteuid() == 0 else []),
        )
        context = await browser.new_context(
            viewport={"width": 1366, "height": 900},
            locale="en-US",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"),
            proxy=self_proxy(),
        )
        context.set_default_timeout(NAV_TIMEOUT_MS)

        async def _guard(route) -> None:
            if route.request.resource_type in ("image", "media", "font", "stylesheet"):
                await route.abort()
            else:
                await route.continue_()

        await context.route("**/*", _guard)

        async def one(item: dict) -> None:
            ad_id = str(item.get("ad_archive_id") or "")
            async with semaphore:
                results[ad_id] = await _read_detail(context, item, log)

        try:
            await asyncio.gather(*(one(item) for item in items))
        finally:
            await context.close()
            await browser.close()
    return results


def self_proxy() -> Optional[dict[str, str]]:
    """The proxy transport for this run, if one is configured."""
    from .meta_ingestor import ProxyPool

    return ProxyPool(proxy_urls()).next()


def verify_candidates(candidate_ids: Optional[Iterable[str]] = None, limit: Optional[int] = None,
                      concurrency: int = VERIFY_CONCURRENCY, job_id: str = "",
                      log: Optional[Callable[[str], None]] = None,
                      progress: Optional[Callable[[int, int, str], None]] = None) -> dict:
    """Stage 2: verify scraped candidates directly on Meta, then store proof.

    Only a definite Meta answer changes a candidate: an active ad becomes
    ``META_VERIFIED`` with its launch date, an ended ad becomes ``META_ENDED`` and
    stays out of the verified library. An unreadable page is recorded as failed
    and can be retried. Nothing is inferred.
    """
    import asyncio

    from . import discovery, store
    from .shopify import detect_domains

    log = log or (lambda _message: None)
    candidates = discovery.candidates_for_verification(candidate_ids, limit=limit)
    started = time.monotonic()
    counts = {"total": len(candidates), "checked": 0, "verified": 0, "ended": 0,
              "not_found": 0, "failed": 0, "unreadable": 0, "duration": 0.0,
              "concurrency": max(1, int(concurrency)), "shopify_stores": 0,
              "cross_checked": 0, "deferred": 0}
    if not candidates:
        return counts

    from . import parser as _parser

    native_candidates: list[dict] = []
    browser_candidates: list[dict] = []
    for candidate in candidates:
        raw = candidate.get("raw_json") or candidate.get("raw") or {}
        if isinstance(raw, str):
            try:
                import json as _json
                raw = _json.loads(raw)
            except Exception:
                raw = {}
        if isinstance(raw, dict) and str(raw.get("ad_archive_id") or "").isdigit():
            native_candidates.append(candidate)
        else:
            browser_candidates.append(candidate)

    # Stage 1 already captured Meta's native GraphQL proof for these rows, so
    # Stage 2 can record them as verified without another browser round-trip.
    for candidate in native_candidates:
        raw = candidate.get("raw_json") or candidate.get("raw") or {}
        if isinstance(raw, str):
            try:
                import json as _json
                raw = _json.loads(raw)
            except Exception:
                raw = {}
        country = str(candidate.get("country") or raw.get("country") or "").upper()[:2]
        try:
            normalized = _parser.normalize_ad(raw, country or "US")
        except Exception:
            normalized = None
        meta_row = normalized or {
            "meta_ad_id": str(candidate.get("meta_ad_id") or candidate.get("source_ad_id") or ""),
            "source_ad_id": str(candidate.get("meta_ad_id") or candidate.get("source_ad_id") or ""),
            "advertiser": candidate.get("advertiser") or "",
            "page_id": str(candidate.get("page_id") or ""),
            "brand": candidate.get("brand") or candidate.get("advertiser") or "",
            "country": country,
            "ad_text": candidate.get("ad_text") or "",
            "headline": candidate.get("headline") or "",
            "cta": candidate.get("cta") or "",
            "landing_url": candidate.get("landing_url") or "",
            "domain": candidate.get("domain") or "",
            "format": candidate.get("format") or "",
            "media_url": candidate.get("media_url") or "",
            "published_at": candidate.get("published_at") or "",
            "days_active": None,
            "publisher_platforms": candidate.get("publisher_platforms") or [],
            "raw": raw,
        }
        ad_id = str(candidate.get("meta_ad_id") or candidate.get("source_ad_id") or "")
        try:
            discovery.apply_verification(
                str(candidate["id"]), status="META_VERIFIED", score=1.0, signals=[],
                reasons=["Native Meta GraphQL proof captured during Stage 1."], meta_row=meta_row,
                meta_ad_id=ad_id, method="meta_graphql_native", response_status="200",
                error="", job_id=job_id, candidate=candidate, rescore=False)
            counts["verified"] += 1
        except Exception as exc:  # noqa: BLE001
            log(f"[stage 2] Native verify failed for {ad_id}: {type(exc).__name__}: {exc}")
            counts["failed"] += 1
        counts["checked"] += 1
        if progress:
            progress(counts["checked"], len(candidates), candidate.get("advertiser") or ad_id)

    candidates = browser_candidates
    if not candidates:
        counts["duration"] = round(time.monotonic() - started, 2)
        try:
            from . import store
            store.rescore_all()
        except Exception:
            pass
        return counts

    items = [{"ad_archive_id": str(candidate.get("meta_ad_id") or candidate.get("source_ad_id") or ""),
              "candidate_id": str(candidate.get("id")), "start_date": candidate.get("published_at") or "",
              "country": candidate.get("country") or ""}
             for candidate in candidates]
    offsite = [candidate for candidate in candidates
               if not str(candidate.get("meta_ad_id") or candidate.get("source_ad_id") or "").isdigit()]
    items = [item for item in items if item["ad_archive_id"].isdigit()]
    if not items:
        if offsite:
            _cross_verify_offsite(offsite, counts, log, job_id, progress)
            if counts["verified"]:
                from . import store

                try:
                    store.rescore_all()
                except Exception:
                    pass
            counts["duration"] = round(time.monotonic() - started, 2)
        return counts
    log(f"[stage 2] Verifying {len(items)} candidate(s) on Meta with concurrency {counts['concurrency']}.")

    from . import config as intel_config

    proxy = intel_config.proxy_url()
    outcomes: dict[str, dict] = {}
    fallback_items: list[dict] = []
    try:
        httpx_outcomes = asyncio.run(_httpx_read_all(items, 20, log, proxy))
    except NotImplementedError:  # Windows child-loop guard
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        httpx_outcomes = asyncio.run(_httpx_read_all(items, 20, log, proxy))
    except Exception as exc:  # noqa: BLE001 - fall back to the browser path
        log(f"[stage 2] Lightweight HTTP verification failed: {type(exc).__name__}: {exc}")
        httpx_outcomes = {}
    for item in items:
        ad_id = str(item.get("ad_archive_id") or "")
        outcome = (httpx_outcomes or {}).get(ad_id)
        if outcome and outcome.get("status") in (DIRECT_STATUS, ENDED_STATUS, NOT_FOUND_STATUS):
            outcomes[ad_id] = outcome
        else:
            fallback_items.append(item)
    if fallback_items:
        log(f"[stage 2] Falling back to Playwright for {len(fallback_items)} candidate(s).")
        try:
            pw_outcomes = asyncio.run(_read_all(fallback_items, counts["concurrency"], log))
        except NotImplementedError:  # Windows child-loop guard
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
            pw_outcomes = asyncio.run(_read_all(fallback_items, counts["concurrency"], log))
        except Exception as exc:  # noqa: BLE001 - the caller records the failure
            log(f"[stage 2] Browser session failed: {type(exc).__name__}: {exc}")
            for candidate in candidates:
                discovery.apply_verification(
                    str(candidate["id"]), status="SOURCE_UNAVAILABLE", score=0.0, signals=[],
                    reasons=[f"Verification session failed: {type(exc).__name__}"], meta_row=None,
                    meta_ad_id="", method="meta_ad_library_detail", response_status="0",
                    error=str(exc)[:300], job_id=job_id, candidate=candidate)
                counts["failed"] += 1
            counts["duration"] = round(time.monotonic() - started, 2)
            return counts
        outcomes.update(pw_outcomes or {})

    verified_domains: list[str] = []
    native = [candidate for candidate in candidates
              if str(candidate.get("meta_ad_id") or candidate.get("source_ad_id") or "").isdigit()]
    for index, candidate in enumerate(native, start=1):
        candidate_id = str(candidate["id"])
        ad_id = str(candidate.get("meta_ad_id") or candidate.get("source_ad_id") or "")
        outcome = outcomes.get(ad_id) or {}
        status = str(outcome.get("status") or "ERROR")
        latency = int(outcome.get("latency_ms") or 0)
        facts = {"ad_archive_id": ad_id, "start_date": outcome.get("start_date") or "",
                 "page_name": candidate.get("advertiser") or "", "days_active": outcome.get("days_active"),
                 "library_id": outcome.get("library_id") or ""}
        counts["checked"] += 1
        if progress:
            progress(index, len(candidates), candidate.get("advertiser") or ad_id)
        if status == DIRECT_STATUS:
            start_date = facts["start_date"] or str(candidate.get("published_at") or "")[:10]
            meta_row = {
                "meta_ad_id": ad_id, "source_ad_id": ad_id,
                "advertiser": candidate.get("advertiser") or "",
                "page_id": str(candidate.get("page_id") or ""),
                "brand": candidate.get("brand") or candidate.get("advertiser") or "",
                "country": str(candidate.get("country") or "").upper(),
                "ad_text": candidate.get("ad_text") or "",
                "headline": candidate.get("headline") or "",
                "cta": candidate.get("cta") or "",
                "landing_url": candidate.get("landing_url") or "",
                "domain": candidate.get("domain") or "",
                "format": candidate.get("format") or "",
                "media_url": candidate.get("media_url") or "",
                "published_at": start_date,
                "days_active": outcome.get("days_active"),
                "publisher_platforms": candidate.get("publisher_platforms") or [],
                "raw": {"verification": "meta_ad_library_detail",
                        "library_id": facts["library_id"], "started": facts["start_date"]},
            }
            discovery.apply_verification(
                candidate_id, status="META_VERIFIED", score=1.0,
                signals=[{"name": "meta_ad_library_detail", "value": ad_id},
                         {"name": "library_id", "value": facts["library_id"] or ad_id},
                         {"name": "started_running", "value": start_date}],
                reasons=["Meta Ad Library reports this advertisement as active."],
                meta_row=meta_row, meta_ad_id=ad_id, method="meta_ad_library_detail",
                response_status="200", error="", job_id=job_id, candidate=candidate,
                latency_ms=latency, rescore=False)
            counts["verified"] += 1
            if candidate.get("domain"):
                verified_domains.append(candidate["domain"])
        elif status == ENDED_STATUS:
            discovery.apply_verification(
                candidate_id, status="META_ENDED", score=1.0, signals=[],
                reasons=["Meta Ad Library reports this advertisement is no longer active."],
                meta_row=None, meta_ad_id=ad_id, method="meta_ad_library_detail",
                response_status="200", error="", job_id=job_id, candidate=candidate,
                latency_ms=latency)
            counts["ended"] += 1
        elif status == NOT_FOUND_STATUS:
            discovery.apply_verification(
                candidate_id, status="UNMATCHED", score=0.0, signals=[],
                reasons=["Meta returned no advertisement with this library id."],
                meta_row=None, meta_ad_id="", method="meta_ad_library_detail",
                response_status="200", error="", job_id=job_id, candidate=candidate,
                latency_ms=latency)
            counts["not_found"] += 1
        elif status == "ERROR":
            discovery.apply_verification(
                candidate_id, status="SOURCE_UNAVAILABLE", score=0.0, signals=[],
                reasons=[outcome.get("error") or "The Meta detail page could not be read."],
                meta_row=None, meta_ad_id="", method="meta_ad_library_detail",
                response_status="0", error=str(outcome.get("error") or ""), job_id=job_id,
                candidate=candidate, latency_ms=latency)
            counts["failed"] += 1
        else:
            discovery.apply_verification(
                candidate_id, status="VERIFICATION_FAILED", score=0.0, signals=[],
                reasons=["Meta returned no definite native status for this advertisement."],
                meta_row=None, meta_ad_id="", method="meta_ad_library_detail",
                response_status="200", error="no definite native status", job_id=job_id,
                candidate=candidate, latency_ms=latency)
            counts["failed"] += 1
            counts["unreadable"] += 1

    if offsite:
        _cross_verify_offsite(offsite, counts, log, job_id, progress, offset=len(items))
    if counts["verified"]:
        # One score refresh for the whole batch, not one per verified row.
        from . import store

        try:
            store.rescore_all()
        except Exception:
            pass

    if verified_domains:
        try:
            found = detect_domains(verified_domains)
            for domain, is_shopify in found.items():
                store.save_shopify(domain, is_shopify)
            counts["shopify_stores"] = sum(1 for found_value in found.values() if found_value)
            log(f"[stage 2] Shopify storefront check: {counts['shopify_stores']} of {len(found)} domain(s).")
        except Exception as exc:  # noqa: BLE001 - storefront check never blocks verification
            log(f"[stage 2] Storefront check skipped ({type(exc).__name__}).")

    counts["duration"] = round(time.monotonic() - started, 2)
    log(f"[stage 2] Done: {counts['verified']} verified, {counts['ended']} ended, "
        f"{counts['not_found']} not found, {counts['failed']} failed in {counts['duration']} s.")
    return counts


def _cross_verify_offsite(candidates: list[dict], counts: dict,
                          log: Callable[[str], None], job_id: str,
                          progress: Optional[Callable[[int, int, str], None]] = None,
                          offset: int = 0) -> None:
    """Ask Meta whether an off-site advertiser runs verified Meta ads.

    The advertiser identity is searched in the Meta Ad Library. A match needs
    exact identity plus corroborating evidence; one brand-name similarity is
    never enough. The number of browser lookups is capped so a large batch does
    not stall, and every deferred candidate stays queued and retryable.
    """
    import os as _os

    from . import matching
    from .sources import ConnectorError, SearchRequest, get_connector

    try:
        cap = max(0, int(_os.environ.get("META_INTEL_OFFSITE_VERIFY_LIMIT") or 8))
    except ValueError:
        cap = 8
    connector = get_connector("meta")
    total = int(counts.get("total") or len(candidates))
    for index, candidate in enumerate(candidates, start=1):
        candidate_id = str(candidate.get("id"))
        advertiser = str(candidate.get("advertiser") or "").strip()
        if index > cap or connector is None or not advertiser:
            counts["deferred"] += 1
            if index == 1:
                log(f"[stage 2] Off-site Meta cross-check capped at {cap}; "
                    "deferred candidates stay queued.")
            continue
        if progress:
            progress(offset + index, total, advertiser)
        counts["checked"] += 1
        counts["cross_checked"] += 1
        try:
            result = connector.search(SearchRequest(
                query=advertiser, countries=[candidate.get("country") or "US"], limit=12,
                log=log))
        except ConnectorError as exc:
            status = "RATE_LIMITED" if exc.code == "RATE_LIMITED" else "SOURCE_UNAVAILABLE"
            from . import discovery

            discovery.apply_verification(
                candidate_id, status=status, score=0.0, signals=[],
                reasons=[f"Meta cross-check failed: {exc}"], meta_row=None, meta_ad_id="",
                method="meta_ad_library_cross_check", response_status=exc.response_status,
                error=str(exc)[:300], job_id=job_id, candidate=candidate)
            counts["failed"] += 1
            continue
        except Exception as exc:  # noqa: BLE001 - reported, never hidden
            from . import discovery

            discovery.apply_verification(
                candidate_id, status="SOURCE_UNAVAILABLE", score=0.0, signals=[],
                reasons=[f"Meta cross-check failed: {type(exc).__name__}"], meta_row=None,
                meta_ad_id="", method="meta_ad_library_cross_check", response_status="0",
                error=str(exc)[:300], job_id=job_id, candidate=candidate)
            counts["failed"] += 1
            continue
        match = matching.best_match(candidate, result.records, lambda _c, _r: 0.0)
        meta_row = match.get("meta") or {}
        from . import discovery

        if match.get("decision") == "META_VERIFIED" and meta_row.get("meta_ad_id"):
            discovery.apply_verification(
                candidate_id, status="META_VERIFIED", score=float(match.get("score") or 1.0),
                signals=match.get("signals") or [], reasons=match.get("reasons") or [],
                meta_row=meta_row, meta_ad_id=str(meta_row.get("meta_ad_id") or ""),
                method="meta_ad_library_cross_check", response_status="200", error="",
                job_id=job_id, candidate=candidate, rescore=False)
            counts["verified"] += 1
            log(f"[stage 2] {advertiser}: cross-verified on Meta as "
                f"{meta_row.get('meta_ad_id')}.")
        else:
            discovery.apply_verification(
                candidate_id, status="UNMATCHED", score=float(match.get("score") or 0.0),
                signals=match.get("signals") or [],
                reasons=["No exact Meta advertiser match with corroborating evidence."],
                meta_row=None, meta_ad_id="", method="meta_ad_library_cross_check",
                response_status="200", error="", job_id=job_id, candidate=candidate)
            counts["not_found"] += 1


def verify_pending(limit: int = 25, max_age_hours: float = VERIFY_MAX_AGE_HOURS,
                   log: Optional[Callable[[str], None]] = None) -> dict:
    """One re-verification pass over the oldest stored proofs."""
    from . import store

    pending = store.pending_verification(limit=limit, max_age_hours=max_age_hours)
    if not pending:
        return {"checked": 0, "changed": 0, "results": []}
    with_start = []
    with store.session() as conn:
        for item in pending:
            row = conn.execute("SELECT start_date FROM ads WHERE ad_archive_id=?", (item["ad_archive_id"],)).fetchone()
            item["start_date"] = row["start_date"] if row else ""
            with_start.append(item)
    results = MetaAdVerifier(log=log).verify_ads(with_start)
    changed = store.apply_verification(results)
    return {"checked": len(with_start), "changed": changed, "results": results}
