"""Proprietary Ad Scale Score (0-100).

The score answers one question: how much evidence is there that this ad (or
this advertiser) is a deliberately scaled paid-media operation? It only uses
facts Meta's own Ad Library payload reported - longevity, platform spread,
creative completeness and duplication across the advertiser's page - plus the
optional Shopify storefront signal. Nothing is estimated or extrapolated.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any


def _days_active(ad: dict, today: dt.date | None = None) -> int:
    value = ad.get("days_active")
    if isinstance(value, int) and value >= 0:
        return value
    start = str(ad.get("start_date") or "")[:10]
    if not start:
        return 0
    try:
        return max(0, ((today or dt.date.today()) - dt.date.fromisoformat(start)).days + 1)
    except ValueError:
        return 0


def _platforms(ad: dict) -> list[str]:
    value = ad.get("publisher_platforms")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = [value] if value else []
    return [str(item) for item in (value or []) if item]


def ad_scale_score(ad: dict, sibling_count: int = 1, today: dt.date | None = None) -> int:
    """0-100 for a single ad record.

    Longevity 35 · duplication 15 · platform spread 20 · freshness 10 ·
    creative completeness 10 · storefront 10.
    """
    days = _days_active(ad, today)
    longevity = min(35.0, 35.0 * min(days, 60) / 60.0)

    duplicate = min(15.0, max(0.0, (min(int(sibling_count or 1), 30) - 1) * 0.75))

    platforms = len(_platforms(ad))
    spread = min(20.0, platforms * 5.0)

    freshness = 0.0
    last_seen = str(ad.get("last_seen_date") or "")[:10]
    if str(ad.get("verification_status") or "").upper() == "DIRECT_META_VERIFIED":
        if last_seen:
            try:
                age = (dt.date.today() - dt.date.fromisoformat(last_seen)).days
                freshness = 10.0 if age <= 1 else 6.0 if age <= 7 else 2.0
            except ValueError:
                freshness = 2.0
        else:
            freshness = 2.0

    creative = 0.0
    if str(ad.get("ad_body") or "").strip():
        creative += 4.0
    if str(ad.get("cta_text") or "").strip():
        creative += 3.0
    if str(ad.get("landing_url") or "").strip():
        creative += 3.0

    store = 10.0 if int(ad.get("shopify_detected") or 0) else (5.0 if str(ad.get("landing_url") or "").strip() else 0.0)

    total = longevity + duplicate + spread + freshness + creative + store
    return int(max(0, min(100, round(total))))


def brand_scale_score(brand: dict) -> int:
    """0-100 for an advertiser group: volume 40 · ad quality 25 · spread 15 ·
    storefront 10 · freshness 10."""
    active = max(0, int(brand.get("active_ads") or 0))
    volume = 40.0 * math.log10(1 + active) / math.log10(51)
    quality = min(25.0, float(brand.get("avg_score") or 0) * 0.25)
    spread = min(15.0, len(brand.get("platforms") or []) * 4.0)
    store = 10.0 if int(brand.get("shopify_detected") or 0) else 0.0
    freshness = 0.0
    last_seen = str(brand.get("last_seen_date") or "")[:10]
    if last_seen:
        try:
            age = (dt.date.today() - dt.date.fromisoformat(last_seen)).days
            freshness = 10.0 if age <= 1 else 6.0 if age <= 7 else 2.0
        except ValueError:
            freshness = 2.0
    return int(max(0, min(100, round(volume + quality + spread + store + freshness))))


def score_band(score: Any) -> str:
    try:
        value = int(score)
    except (TypeError, ValueError):
        value = 0
    if value >= 80:
        return "elite"
    if value >= 60:
        return "strong"
    if value >= 40:
        return "building"
    return "early"
