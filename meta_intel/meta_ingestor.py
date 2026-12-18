"""Direct Meta Ad Library ingestion.

This is the only way ads enter the system. A real Chromium session opens Meta's
official Ad Library, and the GraphQL responses that Meta itself returns to that
page (``/api/graphql/`` — the ``search_ads`` connection) are intercepted and
parsed. No scraping of a rendered list, no proxy of a rendered list, no
third-party ad-spy API.

$0 mode: the host's direct IP, a fresh anonymous browser context, humanized
wheel scrolling and randomized 2.0-3.8 s pauses. If ``PROXY_URLS`` is set, each
session routes through a rotated residential endpoint and a session that hits
HTTP 429 or an empty GraphQL page is retried on a fresh endpoint.
"""
from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional
from urllib.parse import parse_qs, unquote, urlparse

from .config import (
    DELAY_MAX,
    DELAY_MIN,
    DIRECT_STATUS,
    ENDED_STATUS,
    HEADLESS,
    NAV_TIMEOUT_MS,
    proxy_urls,
)
from .parser import ad_library_search_url, find_page_info, iter_ad_nodes, parse_graphql_payload

USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/127.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/127.0.0.0 Safari/537.36",
)
BLOCKED_RESOURCES = {"image", "media", "font", "stylesheet"}
RATE_LIMIT_MARKERS = (
    "you're temporarily blocked",
    "temporarily blocked",
    "something went wrong",
    "please try again later",
    "rate limit",
)


class IngestionError(RuntimeError):
    pass


class RateLimited(IngestionError):
    """Meta answered with a throttle / empty pagination; retry on a new IP."""


def parse_proxy(entry: str) -> Optional[dict[str, str]]:
    raw = str(entry or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    if not parsed.hostname:
        return None
    proxy = {"server": f"{parsed.scheme}://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")}
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
        proxy["password"] = unquote(parsed.password or "")
    return proxy


class ProxyPool:
    """Optional residential rotation. Empty pool => $0 direct mode."""

    def __init__(self, urls: Optional[Iterable[str]] = None):
        entries = list(urls if urls is not None else proxy_urls())
        self.servers = [entry for entry in entries if entry]
        self._index = 0

    @property
    def enabled(self) -> bool:
        return bool(self.servers)

    def next(self) -> Optional[dict[str, str]]:
        if not self.servers:
            return None
        entry = self.servers[self._index % len(self.servers)]
        self._index += 1
        return parse_proxy(entry)


@dataclass
class HarvestOutcome:
    records: list[dict] = field(default_factory=list)
    country: str = ""
    payloads: int = 0
    scrolls: int = 0
    rate_limited: bool = False
    attempts: int = 1
    proxy_used: bool = False
    cursor_pages: int = 0
    empty_cycles: int = 0
    target: int = 0
    feed_end: bool = False
    elapsed: float = 0.0

    @property
    def count(self) -> int:
        return len(self.records)


class MetaAdLibraryIngestor:
    """Playwright-driven, direct-from-Meta ad harvester."""

    def __init__(self, log: Optional[Callable[[str], None]] = None,
                 pool: Optional[ProxyPool] = None,
                 headless: Optional[bool] = None,
                 delay_range: Optional[tuple[float, float]] = None):
        self.log = log or (lambda _m: None)
        self.pool = pool or ProxyPool()
        self.headless = HEADLESS if headless is None else headless
        self.delay_min, self.delay_max = delay_range or (DELAY_MIN, DELAY_MAX)

    # ------------------------------------------------------------ humanization
    def _pause(self) -> None:
        low = max(0.0, float(self.delay_min))
        high = max(low, float(self.delay_max))
        time.sleep(random.uniform(low, high))

    def _scroll(self, page) -> None:
        """Advance the virtualized feed by about one screen, then nudge it.

        A single wheel event often lands on the feed container, not the window,
        so the window is moved, a page-down key is sent and the largest
        scrollable container is advanced when the window could not move. The
        short up/down nudge re-arms the feed's intersection observer.
        """
        viewport = page.viewport_size or {"width": 1440, "height": 900}
        try:
            page.mouse.move(
                random.randint(120, max(160, viewport["width"] - 160)),
                random.randint(120, max(160, viewport["height"] - 200)),
                steps=random.randint(6, 16),
            )
            page.mouse.wheel(0, 1200)
        except Exception:
            pass
        try:
            page.keyboard.press("PageDown")
        except Exception:
            pass
        # The feed fetches its next page when its sentinel enters the viewport.
        # A one-screen step never reaches it, so the document is taken to its
        # bottom; the feed container is moved too when the window cannot move.
        try:
            moved = page.evaluate(
                "(() => { const before = window.scrollY;"
                " window.scrollTo(0, document.body.scrollHeight);"
                " if (window.scrollY > before || document.body.scrollHeight <= window.innerHeight) { return 'window'; }"
                " let best = null;"
                " for (const el of document.querySelectorAll('div')) {"
                "   if (el.scrollHeight > el.clientHeight + 200) {"
                "     if (!best || el.scrollHeight > best.scrollHeight) { best = el; }"
                "   }"
                " }"
                " if (best) { best.scrollTop = best.scrollHeight; return 'container'; }"
                " return 'none'; })()"
            )
        except Exception:
            moved = "none"
        if random.random() < 0.5:
            try:
                page.mouse.wheel(0, -random.randint(200, 420))
                page.wait_for_timeout(random.randint(140, 320))
                page.mouse.wheel(0, 1200)
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            except Exception:
                pass
        if moved == "none":
            try:
                page.evaluate("window.scrollBy(0, Math.round(window.innerHeight * 0.9))")
            except Exception:
                pass

    # ------------------------------------------------------------ browser setup
    def _new_context(self, browser, proxy: Optional[dict]):
        width = random.choice((1366, 1440, 1536, 1600))
        height = random.choice((820, 900, 960))
        context = browser.new_context(
            viewport={"width": width, "height": height},
            locale="en-US",
            timezone_id="UTC",
            user_agent=random.choice(USER_AGENTS),
            java_script_enabled=True,
            bypass_csp=True,
            service_workers="block",
            proxy=proxy or None,
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
            },
        )
        context.set_default_timeout(NAV_TIMEOUT_MS)
        context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "Object.defineProperty(navigator,'languages',{get:()=>['en-US','en']});"
            "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
        )
        context.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in BLOCKED_RESOURCES
            else route.continue_(),
        )
        return context

    # ------------------------------------------------------------ one session
    def _harvest_session(self, target_url: str, country: str, limit: int, max_seconds: float,
                         proxy: Optional[dict]) -> HarvestOutcome:
        from playwright.sync_api import sync_playwright

        outcome = HarvestOutcome(country=country, proxy_used=bool(proxy), target=int(limit))
        found: dict[str, dict] = {}
        batches: list[dict] = []
        signal: dict[str, Any] = {"throttled": False}
        started = time.monotonic()
        deadline = started + max(30.0, float(max_seconds))
        settle = max(1.2, min(7.0, float(self.delay_max) * 2.0 + 1.0))
        max_empty = max(3, int(os.environ.get("META_INTEL_EMPTY_CYCLES") or 6))
        empty = 0
        previous_count = 0

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=self.headless,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                ] + (["--no-sandbox"] if os.name != "nt" and os.geteuid() == 0 else []),
            )
            context = self._new_context(browser, proxy)
            page = context.new_page()
            page.on("response", lambda response: self._capture(response, country, batches, signal))
            try:
                self.log(f"Opening Meta Ad Library for {country}: {target_url}")
                page.goto(target_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)

                # The first result page is server-rendered into the document as
                # JSON, before the feed issues any GraphQL request. Read it once.
                seen_documents: set[int] = set()
                for _attempt in range(12):
                    page.wait_for_timeout(500)
                    self._capture_document(page, country, batches, seen_documents)
                    if any(batch.get("ads") for batch in batches):
                        break

                while time.monotonic() < deadline:
                    added, payloads = self._drain(batches, country, found)
                    outcome.payloads += payloads
                    if signal.get("throttled"):
                        outcome.rate_limited = True
                        raise RateLimited(f"Meta throttled the {country} session")
                    if len(found) >= limit:
                        break
                    if added:
                        empty = 0
                        if len(found) >= previous_count + 10:
                            previous_count = len(found)
                            self.log(f"[{country}] {len(found)} of {limit} ad(s) captured from Meta GraphQL.")
                        continue

                    # No new ads in hand: ask the feed for the next batch.
                    self._scroll(page)
                    outcome.scrolls += 1
                    added = self._settle(page, batches, country, found, outcome, settle, signal)
                    if added:
                        empty = 0
                        previous_count = len(found)
                        self.log(f"[{country}] {len(found)} of {limit} ad(s) captured from Meta GraphQL.")
                        continue

                    empty += 1
                    if empty == 2:
                        # Scrolling stalled: continue with Meta's own next-page
                        # cursor, the exact request the feed itself issues.
                        followed = self._follow_pages(context, batches, country, found,
                                                      outcome, limit, deadline)
                        if followed:
                            empty = 0
                            previous_count = len(found)
                            self.log(f"[{country}] {len(found)} of {limit} ad(s) captured from Meta GraphQL.")
                            continue
                    if empty >= max_empty:
                        outcome.feed_end = True
                        self.log(f"[{country}] End of feed after {empty} empty scroll cycle(s).")
                        break
                    self._pause()
                    if self._blocked(page):
                        outcome.rate_limited = True
                        raise RateLimited(f"Meta throttled the {country} session")
            finally:
                try:
                    context.close()
                finally:
                    browser.close()

        outcome.records = list(found.values())[:limit]
        outcome.empty_cycles = empty
        outcome.elapsed = round(time.monotonic() - started, 1)
        return outcome

    def _capture(self, response, country: str, batches: list[dict], signal: dict[str, Any]) -> None:
        """Keep every GraphQL batch, with the request that produced it."""
        try:
            url = response.url or ""
        except Exception:
            return
        if "/api/graphql" not in url:
            return
        try:
            status = int(response.status or 0)
        except Exception:
            status = 0
        if status == 429:
            signal["throttled"] = True
            return
        try:
            payload = response.json()
        except Exception:
            return
        if not isinstance(payload, (dict, list)):
            return
        info = find_page_info(payload)
        batches.append({
            "request": getattr(response, "request", None),
            "payload": payload,
            "ads": sum(1 for _ in iter_ad_nodes(payload)),
            "cursor": str(info.get("end_cursor") or ""),
            "has_next": bool(info.get("has_next_page")),
            "consumed": False,
            "country": country,
        })

    def _capture_document(self, page, country: str, batches: list[dict], seen: set[int]) -> int:
        """Read the server-rendered search JSON that the first page embeds."""
        try:
            texts = page.eval_on_selector_all(
                "script[type='application/json']", "els => els.map(e => e.textContent || '')")
        except Exception:
            return 0
        added = 0
        for text in texts or []:
            if not isinstance(text, str) or "ad_archive_id" not in text:
                continue
            key = hash(text[:4000] + str(len(text)))
            if key in seen:
                continue
            seen.add(key)
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                continue
            info = find_page_info(payload)
            batches.append({
                "request": None,
                "payload": payload,
                "ads": sum(1 for _ in iter_ad_nodes(payload)),
                "cursor": str(info.get("end_cursor") or ""),
                "has_next": bool(info.get("has_next_page")),
                "consumed": False,
                "country": country,
                "document": True,
            })
            added += 1
        return added

    def _drain(self, batches: list[dict], country: str, found: dict[str, dict]) -> tuple[int, int]:
        recorded = 0
        payloads = 0
        for batch in batches:
            if batch.get("consumed"):
                continue
            batch["consumed"] = True
            payloads += 1
            for record in parse_graphql_payload(batch["payload"], country or batch.get("country") or ""):
                ad_id = record["ad_archive_id"]
                previous = found.get(ad_id)
                if previous is None:
                    found[ad_id] = record
                    recorded += 1
                elif (previous.get("verification_status") == ENDED_STATUS
                      and record.get("verification_status") == DIRECT_STATUS):
                    # Never downgrade a live ad because another copy of the node looked ended.
                    found[ad_id] = record
        return recorded, payloads

    def _settle(self, page, batches: list[dict], country: str, found: dict[str, dict],
                outcome: HarvestOutcome, timeout: float, signal: dict[str, Any]) -> int:
        """Wait a bounded time for the scroll to produce the next GraphQL batch."""
        deadline = time.monotonic() + max(0.5, float(timeout))
        added = 0
        while time.monotonic() < deadline:
            page.wait_for_timeout(350)
            new_records, payloads = self._drain(batches, country, found)
            outcome.payloads += payloads
            if signal.get("throttled"):
                outcome.rate_limited = True
                raise RateLimited("Meta returned HTTP 429")
            added += new_records
            if new_records:
                break
        return added

    def _follow_pages(self, context, batches: list[dict], country: str, found: dict[str, dict],
                      outcome: HarvestOutcome, limit: int, deadline: float) -> int:
        """Continue with Meta's own next-page cursor.

        The feed's search request is replayed unchanged except for the cursor
        value Meta returned, against the same session. This is the same call the
        page makes when a person scrolls, so no extra data is requested and no
        limit is bypassed.
        """
        source = None
        for batch in reversed(batches):
            request = batch.get("request")
            if request is None or not batch.get("cursor"):
                continue
            if not str(getattr(request, "post_data", "") or ""):
                continue
            source = batch
            if batch.get("ads"):
                break
        if source is None:
            return 0
        request = source["request"]
        parsed = parse_qs(str(getattr(request, "post_data", "") or ""))
        try:
            variables = json.loads(parsed["variables"][0])
        except (KeyError, IndexError, ValueError):
            return 0
        if not isinstance(variables, dict):
            return 0
        cursor = str(source.get("cursor") or "")
        added_total = 0
        pages = 0
        while cursor and time.monotonic() < deadline and len(found) < limit and pages < 60:
            variables["cursor"] = cursor
            form = {key: values[0] for key, values in parsed.items() if values}
            form["variables"] = json.dumps(variables)
            headers = {"content-type": "application/x-www-form-urlencoded"}
            if form.get("fb_api_req_friendly_name"):
                headers["x-fb-friendly-name"] = form["fb_api_req_friendly_name"]
            try:
                response = context.request.post(request.url, form=form, headers=headers,
                                                timeout=NAV_TIMEOUT_MS)
            except Exception as exc:
                self.log(f"[{country}] Next-page request failed ({type(exc).__name__}).")
                return added_total
            if response.status == 429:
                outcome.rate_limited = True
                raise RateLimited("Meta returned HTTP 429 on the next page")
            if response.status != 200:
                self.log(f"[{country}] Next-page request returned HTTP {response.status}.")
                return added_total
            try:
                payload = response.json()
            except Exception:
                return added_total
            pages += 1
            outcome.cursor_pages += 1
            outcome.payloads += 1
            for record in parse_graphql_payload(payload, country):
                ad_id = record["ad_archive_id"]
                if ad_id not in found:
                    found[ad_id] = record
                    added_total += 1
            info = find_page_info(payload)
            next_cursor = str(info.get("end_cursor") or "")
            if not info.get("has_next_page") or not next_cursor or next_cursor == cursor:
                outcome.feed_end = True
                break
            cursor = next_cursor
            self._pause()
        return added_total

    @staticmethod
    def _blocked(page) -> bool:
        try:
            text = page.inner_text("body")[:4000].lower()
        except Exception:
            return False
        return any(marker in text for marker in RATE_LIMIT_MARKERS)

    # ------------------------------------------------------------ public API
    def harvest(self, country: str, query: str = "", page_id: str = "", limit: int = 120,
                max_seconds: float = 150.0, retries: int = 2) -> HarvestOutcome:
        """Harvest one country (optionally one advertiser or keyword).

        Retries rotate to a fresh proxy endpoint when one is configured; in $0
        mode a single retry is attempted only for a throttle.
        """
        target = ad_library_search_url(country, query=query, page_id=page_id)
        local_target = ("127.0.0.1" in target) or ("localhost" in target)
        attempts = 0
        last_error: Optional[Exception] = None
        while attempts <= max(0, retries):
            attempts += 1
            proxy = None if local_target else self.pool.next()
            try:
                outcome = self._harvest_session(target, country, limit, max_seconds, proxy)
                outcome.attempts = attempts
                if outcome.count == 0 and self.pool.enabled and attempts <= retries:
                    self.log(f"[{country}] Empty GraphQL pagination; rotating proxy and retrying.")
                    self._pause()
                    continue
                return outcome
            except RateLimited as exc:
                last_error = exc
                self.log(f"[{country}] {exc}; attempt {attempts}.")
                if attempts > retries:
                    break
                if self.pool.enabled:
                    self.log(f"[{country}] Rotating to the next residential endpoint.")
                else:
                    self.log(f"[{country}] No proxy configured ($0 mode); waiting before retrying.")
                    time.sleep(min(30.0, 6.0 * attempts))
        raise IngestionError(str(last_error) if last_error else "Meta returned no ads")


def required_proof(record: dict) -> bool:
    """A stored row must carry Meta's own native identifiers."""
    return bool(record.get("ad_archive_id")) and str(record.get("verification_status")) in (DIRECT_STATUS, ENDED_STATUS)
