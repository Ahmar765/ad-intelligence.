"""CSV / JSON exports.

Every export carries Meta's native identifiers and the direct proof URL, plus
the verification state and timestamp recorded at ingestion or re-verification.
No credential, API key or third-party source name is ever written.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
from typing import Any

from . import store
from .config import INGEST_SOURCE, SOURCE_LABEL

FIELDS = (
    ("ad_archive_id", "Ad Archive ID"),
    ("meta_ad_library_url", "Meta Ad Library URL"),
    ("page_id", "Page ID"),
    ("page_name", "Page Name"),
    ("country", "Country"),
    ("publisher_platforms", "Publisher Platforms"),
    ("start_date", "Start Date"),
    ("last_seen_date", "Last Seen Date"),
    ("days_active", "Days Active"),
    ("ad_scale_score", "Ad Scale Score"),
    ("verification_status", "Verification Status"),
    ("verified_at", "Verified At"),
    ("ad_title", "Ad Title"),
    ("ad_body", "Ad Text"),
    ("cta_text", "CTA"),
    ("landing_url", "Landing URL"),
    ("shopify_domain", "Shopify Domain"),
    ("shopify_detected", "Shopify Detected"),
    ("display_format", "Display Format"),
    ("source", "Source"),
)


def _flat(row: dict) -> dict[str, Any]:
    flat = {}
    for key, _label in FIELDS:
        value = row.get(key)
        if key == "publisher_platforms" and isinstance(value, list):
            value = " | ".join(str(item) for item in value)
        if key == "shopify_detected":
            value = "yes" if value else "no"
        flat[key] = "" if value is None else value
    return flat


def fetch(country="", min_days=0, max_days=0, q="", status="all", page_id="",
          shopify_only=False) -> list[dict]:
    return store.export_ads(country=country, min_days=min_days, max_days=max_days, q=q,
                            status=status, page_id=page_id, shopify_only=shopify_only)


def to_csv(rows: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=[key for key, _ in FIELDS], extrasaction="ignore")
    writer.writerow({key: label for key, label in FIELDS})
    for row in rows:
        writer.writerow(_flat(row))
    return buffer.getvalue()


def to_json(rows: list[dict]) -> str:
    return json.dumps(
        {
            "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "source": SOURCE_LABEL,
            "ingestion": INGEST_SOURCE,
            "verification": "Native Meta Ad Library payload stored at ingestion, re-checked on the ad's Meta page",
            "total": len(rows),
            "ads": [_flat(row) for row in rows],
        },
        indent=2,
        ensure_ascii=False,
    )


def filename(extension: str) -> str:
    return f"meta-ad-intel-{dt.datetime.now().strftime('%Y%m%d-%H%M')}.{extension}"
