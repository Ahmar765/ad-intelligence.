"""Parsing of Meta Ad Library payloads into verified ad records.

The functions here are deliberately tolerant: Meta reshapes its GraphQL
response over time, so an ad node is recognised by the presence of an
``ad_archive_id`` rather than by one fixed path. Whatever the envelope looks
like, the record we store is the same native proof Meta returned.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
from typing import Any, Iterable, Iterator, Optional

from .config import DIRECT_STATUS, ENDED_STATUS, INGEST_SOURCE, META_BASE_URL, SOURCE_LABEL

AD_ID_KEYS = ("ad_archive_id", "adArchiveID", "adArchiveId", "ad_archive_ID")
PAGE_ID_KEYS = ("page_id", "pageID", "pageId")
PAGE_NAME_KEYS = ("page_name", "pageName")
START_KEYS = ("start_date", "startDate", "ad_delivery_start_time")
END_KEYS = ("end_date", "endDate", "ad_delivery_stop_time")
ACTIVE_KEYS = ("is_active", "isActive")
PLATFORM_KEYS = ("publisher_platform", "publisher_platforms", "publisherPlatform")
COLLATION_KEYS = ("collation_count", "collationCount")

PLATFORM_LABELS = {
    "facebook": "Facebook",
    "instagram": "Instagram",
    "audience_network": "Audience Network",
    "messenger": "Messenger",
    "threads": "Threads",
}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def ad_library_url(ad_archive_id: str) -> str:
    """The one native proof link used by the API, the UI and every export."""
    return f"{META_BASE_URL}/ads/library/?id={ad_archive_id}"


def ad_library_search_url(country: str = "ALL", query: str = "", page_id: str = "") -> str:
    """A direct Ad Library search URL for a country / keyword / advertiser."""
    scope = str(country or "ALL").strip().upper() or "ALL"
    base = (
        f"{META_BASE_URL}/ads/library/?active_status=active&ad_type=all&country={scope}"
        "&is_targeted_country=false&media_type=all"
    )
    if page_id:
        return f"{base}&search_type=page&view_all_page_id={page_id}"
    if query:
        from urllib.parse import quote

        return f"{base}&q={quote(query)}&search_type=keyword_unordered"
    return f"{base}&q=&search_type=keyword_unordered"


# ------------------------------------------------------------------ small helpers
def _first(node: dict, keys: Iterable[str]) -> Any:
    for key in keys:
        if key in node and node[key] not in (None, "", [], {}):
            return node[key]
    return None


def _ad_id(node: dict) -> str:
    for key in AD_ID_KEYS:
        value = node.get(key)
        if value not in (None, "", 0):
            return str(value).strip()
    return ""


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        value = value.get("text") or value.get("markup") or value.get("__html") or ""
    text = str(value)
    text = html.unescape(_TAG_RE.sub(" ", text))
    return _WS_RE.sub(" ", text).strip()


# Unresolved Meta dynamic-catalog macros, e.g. {{product.name}} or {{product.brand}}.
_PLACEHOLDER_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)

# Ad-network / app-store redirect hosts. These are never the advertiser's own
# storefront, so they must not produce a merchant domain or a Shopify tag.
NOISE_DOMAINS = frozenset({
    "criteo.com", "criteo.net", "doubleclick.net", "googlesyndication.com",
    "googleadservices.com", "googleadservices.co.uk", "itunes.apple.com",
    "apps.apple.com", "play.google.com", "adjust.com", "app.adjust.com",
    "appsflyer.com", "branch.io", "app.link", "onelink.me",
    "l.facebook.com", "lm.facebook.com",
})


def is_noise_domain(host: str) -> bool:
    """True for ad-tech redirect hosts and app stores, never for a merchant."""
    value = str(host or "").strip().lower().lstrip(".")
    if not value:
        return False
    return any(value == blocked or value.endswith("." + blocked) for blocked in NOISE_DOMAINS)


def clean_creative(value: Any) -> str:
    """Clean ad copy and drop unresolved Meta dynamic placeholders."""
    text = _clean_text(value)
    if not text:
        return ""
    text = _PLACEHOLDER_RE.sub(" ", text)
    text = re.sub(r"\(\s*\)|\[\s*\]|\{\s*\}", " ", text)
    text = re.sub(r"\s*([,;:|])\s*(?=[,;:|])", "", text)
    return _WS_RE.sub(" ", text).strip(" -–—,;:|")


def to_date(value: Any) -> Optional[dt.date]:
    """Meta sends unix seconds, milliseconds, or an ISO date string."""
    if value in (None, "", 0, "0"):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        try:
            stamp = float(value)
        except (TypeError, ValueError):
            return None
        if stamp > 10_000_000_000:  # milliseconds
            stamp /= 1000.0
        try:
            return dt.datetime.fromtimestamp(stamp, tz=dt.timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        pass
    try:
        return dt.datetime.fromisoformat(text).date()
    except ValueError:
        return None


def iso_now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def normalize_platforms(value: Any) -> list[str]:
    """Meta returns lowercase slugs (or dicts); store display labels."""
    items: list[Any] = []
    if isinstance(value, str):
        items = re.split(r"[,\s]+", value)
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    out: list[str] = []
    for item in items:
        if isinstance(item, dict):
            item = item.get("publisher_platform") or item.get("value") or item.get("name") or ""
        slug = str(item or "").strip().lower().replace(" ", "_")
        if not slug:
            continue
        label = PLATFORM_LABELS.get(slug, slug.replace("_", " ").title())
        if label not in out:
            out.append(label)
    return out


def iter_ad_nodes(payload: Any) -> Iterator[dict]:
    """Yield every ad node in a GraphQL payload, whatever the envelope."""
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if _ad_id(node):
                yield node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def find_page_info(payload: Any) -> dict:
    """Locate the pagination cursor block for a search connection."""
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "has_next_page" in node or "end_cursor" in node:
                return node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return {}


def has_more(payload: Any) -> bool:
    info = find_page_info(payload)
    return bool(info.get("has_next_page"))


def _snapshot(node: dict) -> dict:
    snapshot = node.get("snapshot")
    return snapshot if isinstance(snapshot, dict) else {}


def _snapshot_link(snapshot: dict) -> str:
    direct = _first(snapshot, ("link_url", "linkUrl"))
    if direct:
        return str(direct).strip()
    for card in snapshot.get("cards") or []:
        if isinstance(card, dict):
            link = _first(card, ("link_url", "linkUrl"))
            if link:
                return str(link).strip()
    for item in snapshot.get("extra_links") or []:
        if isinstance(item, dict):
            link = _first(item, ("link_url", "linkUrl"))
            if link:
                return str(link).strip()
    return ""


def domain_of(url: str) -> str:
    from urllib.parse import urlparse

    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        host = (urlparse(text).hostname or "").lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _sequence_url(items: Any, keys: Iterable[str]) -> str:
    if not isinstance(items, (list, tuple)):
        return ""
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in keys:
            value = item.get(key)
            if value:
                return str(value).strip()
    return ""


def _snapshot_media(snapshot: dict) -> tuple[str, str]:
    """The creative thumbnail Meta's own payload returned (image or video poster)."""
    if not isinstance(snapshot, dict):
        return "", ""
    image = _sequence_url(snapshot.get("images"),
                          ("original_image_url", "resized_image_url", "image_url", "url"))
    if image:
        return image, "image"
    videos = snapshot.get("videos")
    poster = _sequence_url(videos, ("video_preview_image_url", "preview_image_url", "original_image_url"))
    if poster:
        return poster, "video"
    source = _sequence_url(videos, ("video_hd_url", "video_sd_url", "video_url"))
    if source:
        return source, "video"
    cards = snapshot.get("cards")
    image = _sequence_url(cards, ("original_image_url", "resized_image_url", "image_url"))
    if image:
        return image, "image"
    source = _sequence_url(cards, ("video_hd_url", "video_sd_url"))
    if source:
        return source, "video"
    for key in ("original_image_url", "image_url", "thumbnail_url"):
        if snapshot.get(key):
            return str(snapshot[key]).strip(), "image"
    return "", ""


def media_from_node(node: dict) -> tuple[str, str]:
    """Media for a raw Meta ad node, used to backfill older stored rows."""
    return _snapshot_media(_snapshot(node) if isinstance(node, dict) else {})


def normalize_ad(node: dict, country: str = "", today: Optional[dt.date] = None, now: Optional[str] = None) -> Optional[dict]:
    """Turn one native Meta ad node into the record this system stores."""
    ad_archive_id = _ad_id(node)
    if not ad_archive_id:
        return None
    snapshot = _snapshot(node)
    today = today or dt.date.today()
    verified_at = now or iso_now()

    page_id = str(_first(node, PAGE_ID_KEYS) or _first(snapshot, PAGE_ID_KEYS) or "").strip()
    page_name = _clean_text(_first(node, PAGE_NAME_KEYS) or _first(snapshot, PAGE_NAME_KEYS) or "")

    start = to_date(_first(node, START_KEYS)) or to_date(_first(snapshot, START_KEYS))
    end = to_date(_first(node, END_KEYS)) or to_date(_first(snapshot, END_KEYS))
    active_flag = _first(node, ACTIVE_KEYS)
    if active_flag is None:
        active_flag = _first(snapshot, ACTIVE_KEYS)

    # Meta's explicit active flag is authoritative. Its search payload can carry a
    # scheduled/past end_date for an ad Meta still reports as active, so the date is
    # only used as a fallback when the node has no flag at all.
    ended = False
    if isinstance(active_flag, bool):
        ended = not active_flag
    elif isinstance(active_flag, str):
        ended = active_flag.strip().lower() in ("false", "0", "inactive", "ended", "stopped")
    elif isinstance(active_flag, (int, float)):
        ended = not bool(active_flag)
    elif end is not None and end < today:
        ended = True

    if start:
        finish = end if ended and end else today
        days_active = max(0, (finish - start).days + 1)
    else:
        days_active = None

    platforms = normalize_platforms(_first(node, PLATFORM_KEYS) or _first(snapshot, PLATFORM_KEYS))

    title = clean_creative(snapshot.get("title") or snapshot.get("caption"))
    body = clean_creative(snapshot.get("body") or _first(snapshot, ("ad_creative_body", "body_text")))
    cta = clean_creative(snapshot.get("cta_text") or snapshot.get("cta_type"))
    # A creative can arrive with nothing but dynamic catalog macros. Fall back to
    # the headline, then a clean description, so a card never shows raw {{...}}.
    if not body:
        body = title or (f"Sponsored creative from {page_name}" if page_name
                         else "Creative captured directly from the Meta Ad Library.")
    if not title:
        title = body if len(body) <= 90 else ""
    landing_url = _snapshot_link(snapshot)
    if is_noise_domain(domain_of(landing_url)):
        landing_url = ""
    media_url, media_type = _snapshot_media(snapshot)
    display_format = _clean_text(snapshot.get("display_format") or snapshot.get("displayFormat"))
    snapshot_url = str(snapshot.get("snapshot_url") or "").strip()

    collation = _first(node, COLLATION_KEYS)
    try:
        duplicate_count = int(collation) if collation is not None else 1
    except (TypeError, ValueError):
        duplicate_count = 1

    return {
        "ad_archive_id": ad_archive_id,
        "scan_country": str(country or "").strip().upper(),
        "advertiser_origin_country": "",
        "page_id": page_id,
        "page_name": page_name,
        "country": str(country or "").strip().upper(),
        "meta_ad_library_url": ad_library_url(ad_archive_id),
        "start_date": start.isoformat() if start else "",
        "last_seen_date": today.isoformat(),
        "days_active": days_active,
        "publisher_platforms": json.dumps(platforms, ensure_ascii=False),
        "ad_body": body[:4000],
        "ad_title": title[:300],
        "cta_text": cta[:120],
        "landing_url": landing_url[:1000],
        "display_format": display_format[:80],
        "snapshot_url": snapshot_url[:1000],
        "media_url": media_url[:1000],
        "media_type": media_type[:20],
        "duplicate_count": max(1, duplicate_count),
        "verification_status": ENDED_STATUS if ended else DIRECT_STATUS,
        "verified_at": verified_at,
        "source": INGEST_SOURCE,
        "source_label": SOURCE_LABEL,
        "raw_json": json.dumps(node, ensure_ascii=False)[:20000],
        "shopify_domain": "",
        "shopify_detected": 0,
        "ad_scale_score": 0,
    }


def parse_graphql_payload(payload: Any, country: str, today: Optional[dt.date] = None,
                          now: Optional[str] = None) -> list[dict]:
    """All ad records in one intercepted GraphQL payload, de-duplicated by id."""
    records: list[dict] = []
    seen: set[str] = set()
    for node in iter_ad_nodes(payload):
        record = normalize_ad(node, country, today, now)
        if not record or record["ad_archive_id"] in seen:
            continue
        seen.add(record["ad_archive_id"])
        records.append(record)
    return records


def load_json(text: str) -> Any:
    return json.loads(text)
