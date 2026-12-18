"""Competitor intelligence: canonical competitors, lifecycle and evidence.

A competitor is one advertiser *entity*, never one similar name. Identity order:

1. Meta Page ID  -> ``page:<id>``  (two pages are never merged by name)
2. Store domain  -> ``domain:<host>``
3. Exact name + country -> ``name:<normalized>|<CC>``

Ads come from ``discovered_ads``; Meta launch dates and active state come from
the matched ``ads`` row only. A launch date is labelled by its real origin:
``meta_confirmed``, ``source_observed`` or ``unknown``. Nothing is invented.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any, Iterable, Optional

from . import schema_research, store

NEW = "new"
WINNING = "winning"
SCALING = "scaling"
UNKNOWN = "unknown"

LIFECYCLE_LABELS = {
    NEW: "New test (1–4 days)",
    WINNING: "Winning trajectory (5–12 days)",
    SCALING: "Scaling / old (13+ days)",
    UNKNOWN: "Launch date unknown",
}

LIFECYCLE_TONES = {NEW: "warn", WINNING: "ok", SCALING: "neutral", UNKNOWN: "neutral"}

LIFECYCLE_SHORT = {
    NEW: "New 1–4d",
    WINNING: "Winning 5–12d",
    SCALING: "Scaling 13d+",
    UNKNOWN: "Unknown",
}

AD_SELECT = """
SELECT d.id, d.source, d.source_ad_id, d.source_url, d.advertiser, d.page_id, d.brand,
       d.country, d.ad_text, d.headline, d.cta, d.landing_url, d.domain, d.format,
       d.media_url, d.published_at, d.collected_at, d.meta_ad_id, d.verification_status,
       d.confidence, d.verified_at, d.match_summary, d.job_id,
       a.verification_status AS meta_status, a.start_date AS meta_start,
       a.last_seen_date AS meta_last_seen, a.shopify_detected AS meta_shopify,
       a.page_name AS meta_page_name, a.page_id AS meta_page_id, a.days_active AS meta_days_active,
       a.media_url AS meta_media_url, a.media_type AS meta_media_type,
       a.display_format AS meta_format
FROM discovered_ads d
LEFT JOIN ads a ON a.ad_archive_id = d.meta_ad_id AND COALESCE(d.meta_ad_id, '') <> ''
"""


def _now() -> str:
    return schema_research.now()


def _loads(value: Any) -> Any:
    return schema_research.jload(value)


def normalize_name(name: str) -> str:
    text = re.sub(r"\(.*?\)", "", str(name or "").lower())
    text = re.sub(r"\b(inc|llc|ltd|limited|gmbh|sarl|sas|bv|ag|co|company|official)\b", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return re.sub(r"\s+", " ", text)


def competitor_key(row: dict) -> str:
    page_id = str(row.get("page_id") or row.get("meta_page_id") or "").strip()
    if page_id:
        return f"page:{page_id}"
    domain = str(row.get("domain") or "").strip().lower()
    if domain:
        return f"domain:{domain}"
    name = normalize_name(row.get("advertiser") or row.get("brand") or "")
    return f"name:{name or 'unknown'}|{str(row.get('country') or '').upper()[:2]}"


def claim_source(row: dict) -> tuple[str, str]:
    """Return (launch_date, launch_source) with no invented value."""
    meta_start = str(row.get("meta_start") or "").strip()[:10]
    if meta_start:
        return meta_start, "meta_confirmed"
    observed = str(row.get("published_at") or "").strip()[:10]
    if re.match(r"^\d{4}-\d{2}-\d{2}$", observed):
        return observed, "source_observed"
    return "", "unknown"


def lifecycle_bucket(launch_date: str, today: Optional[dt.date] = None) -> dict:
    def unknown() -> dict:
        return {"key": UNKNOWN, "label": LIFECYCLE_LABELS[UNKNOWN], "tone": "neutral",
                "short": LIFECYCLE_SHORT[UNKNOWN], "days_live": None}

    if not launch_date:
        return unknown()
    try:
        started = dt.date.fromisoformat(str(launch_date)[:10])
    except ValueError:
        return unknown()
    reference = today or dt.datetime.now(dt.timezone.utc).date()
    days = max(0, (reference - started).days)
    if days <= 4:
        key = NEW
    elif days <= 12:
        key = WINNING
    else:
        key = SCALING
    return {"key": key, "label": LIFECYCLE_LABELS[key], "tone": LIFECYCLE_TONES[key],
            "short": LIFECYCLE_SHORT[key], "days_live": days}


def _active(row: dict) -> Optional[bool]:
    state = str(row.get("meta_status") or "").upper()
    if state == "DIRECT_META_VERIFIED":
        return True
    if state == "ENDED":
        return False
    return None


def _ad(row: dict) -> dict:
    launch, launch_source = claim_source(row)
    bucket = lifecycle_bucket(launch)
    meta_id = str(row.get("meta_ad_id") or "").strip()
    return {
        "id": row.get("id"),
        "source": row.get("source") or "",
        "source_ad_id": row.get("source_ad_id") or "",
        "source_url": row.get("source_url") or "",
        "advertiser": row.get("advertiser") or "",
        "page_id": row.get("page_id") or row.get("meta_page_id") or "",
        "country": (row.get("country") or "").upper(),
        "ad_text": row.get("ad_text") or "",
        "headline": row.get("headline") or "",
        "landing_url": row.get("landing_url") or "",
        "domain": row.get("domain") or "",
        "format": row.get("format") or row.get("meta_format") or "",
        "media_url": row.get("media_url") or row.get("meta_media_url") or "",
        "media_type": row.get("media_type") or row.get("media_type") or "",
        "published_at": row.get("published_at") or "",
        "collected_at": row.get("collected_at") or "",
        "verification_status": str(row.get("verification_status") or "PENDING").upper(),
        "confidence": round(float(row.get("confidence") or 0), 3),
        "meta_ad_id": meta_id,
        "meta_url": f"https://www.facebook.com/ads/library/?id={meta_id}" if meta_id else "",
        "launch_date": launch,
        "launch_source": launch_source,
        "days_live": bucket["days_live"],
        "lifecycle": bucket,
        "active": _active(row),
        "match_summary": _loads(row.get("match_summary")) or {},
        "job_id": row.get("job_id") or "",
        "shopify_detected": int(row.get("meta_shopify") or 0),
        "verified_at": row.get("verified_at") or "",
    }


# ---------------------------------------------------------------- filters
def _ads_where(filters: Optional[dict] = None) -> tuple[str, list[Any]]:
    filters = filters or {}
    where, params = ["1=1"], []
    launch = "COALESCE(NULLIF(a.start_date,''), NULLIF(d.published_at,''))"
    term = str(filters.get("q") or filters.get("advertiser") or "").strip()[:160]
    if term:
        like = f"%{term}%"
        where.append("(d.advertiser LIKE ? OR d.brand LIKE ? OR d.domain LIKE ? "
                     "OR d.landing_url LIKE ? OR d.ad_text LIKE ? OR d.headline LIKE ?)")
        params.extend([like] * 6)
    countries = [c.strip().upper() for c in str(filters.get("country") or filters.get("countries") or "").replace(";", ",").split(",") if c.strip()]
    countries = [c[:2] for c in countries if len(c) >= 2][:12]
    if countries:
        where.append(f"UPPER(d.country) IN ({','.join('?' for _ in countries)})")
        params.extend(countries)
    status = str(filters.get("status") or "all").upper()
    if status not in ("", "ALL"):
        if status == "VERIFIED":
            where.append("d.verification_status = 'META_VERIFIED'")
        elif status == "UNVERIFIED":
            where.append("d.verification_status <> 'META_VERIFIED'")
        elif status == "ACTIVE":
            where.append("a.verification_status = 'DIRECT_META_VERIFIED'")
        elif status == "INACTIVE":
            where.append("a.verification_status = 'ENDED'")
        else:
            where.append("d.verification_status = ?")
            params.append(status)
    lifecycle = str(filters.get("lifecycle") or "all").lower()
    if lifecycle == NEW:
        where.append(f"{launch} <> '' AND {launch} >= date('now', '-4 days')")
    elif lifecycle == WINNING:
        where.append(f"{launch} <> '' AND {launch} BETWEEN date('now', '-12 days') AND date('now', '-5 days')")
    elif lifecycle == SCALING:
        where.append(f"{launch} <> '' AND {launch} < date('now', '-12 days')")
    elif lifecycle == UNKNOWN:
        where.append(f"{launch} = ''")
    domain = str(filters.get("domain") or "").strip().lower()[:120]
    if domain:
        where.append("LOWER(COALESCE(NULLIF(d.domain,''), d.landing_url)) LIKE ?")
        params.append(f"%{domain}%")
    if filters.get("date_from"):
        where.append(f"{launch} >= ?")
        params.append(str(filters["date_from"])[:10])
    if filters.get("date_to"):
        where.append(f"{launch} <> '' AND {launch} <= ?")
        params.append(str(filters["date_to"])[:10])
    if filters.get("source") and str(filters["source"]) not in ("", "all"):
        where.append("d.source = ?")
        params.append(str(filters["source"]).lower())
    if filters.get("execution_id"):
        # Scope to every candidate this execution observed, including records
        # that already existed from an earlier scan (updated, not re-inserted).
        where.append(
            "(d.job_id IN (SELECT discovery_job_id FROM research_executions WHERE id = ?) "
            " OR d.id IN (SELECT discovered_id FROM ad_source_observations WHERE job_id IN "
            " (SELECT discovery_job_id FROM research_executions WHERE id = ?)))")
        params.extend([str(filters["execution_id"]), str(filters["execution_id"])])
    return " AND ".join(where), params


def _evidence_map(ids: Iterable[str]) -> dict[str, dict]:
    ids = [str(item) for item in ids if item][:400]
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with store.session() as conn:
        rows = conn.execute(
            f"SELECT discovered_id, status, method, checked_at, response_status, signals, error "
            f"FROM verification_evidence WHERE discovered_id IN ({placeholders}) "
            f"ORDER BY checked_at DESC, id DESC", ids).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        key = str(row["discovered_id"])
        if key in out:
            continue
        out[key] = {
            "status": row["status"], "method": row["method"], "checked_at": row["checked_at"],
            "response_status": row["response_status"],
            "signals": _loads(row["signals"]) or [], "error": row["error"],
        }
    return out


def _group(ads: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for ad in ads:
        groups.setdefault(competitor_key(ad), []).append(ad)
    out = []
    for key, members in groups.items():
        out.append(_summarize(key, members))
    return out


def _summarize(key: str, members: list[dict]) -> dict:
    members = sorted(members, key=lambda item: (item.get("collected_at") or "", item.get("id") or ""), reverse=True)
    verified = [ad for ad in members if ad["verification_status"] == "META_VERIFIED"]
    active = [ad for ad in verified if ad.get("active") is True]
    inactive = [ad for ad in verified if ad.get("active") is False]
    launches = [ad["launch_date"] for ad in members if ad["launch_date"]]
    latest = max(launches) if launches else ""
    earliest = min(launches) if launches else ""
    newest = members[0]
    bucket = lifecycle_bucket(latest)
    return {
        "key": key,
        "advertiser": newest.get("advertiser") or "Unknown advertiser",
        "page_id": newest.get("page_id") or "",
        "domain": next((ad["domain"] for ad in members if ad["domain"]), ""),
        "country": next((ad["country"] for ad in members if ad["country"]), ""),
        "shopify_detected": max((int(ad.get("shopify_detected") or 0) for ad in members), default=0),
        "first_seen": min((ad["collected_at"] for ad in members if ad["collected_at"]), default=""),
        "last_seen": max((ad["collected_at"] for ad in members if ad["collected_at"]), default=""),
        "ads_discovered": len(members),
        "ads_verified": len(verified),
        "ads_active": len(active),
        "ads_inactive": len(inactive),
        "ads_unverified": len(members) - len(verified),
        "latest_launch": latest,
        "earliest_launch": earliest,
        "launch_source": next((ad["launch_source"] for ad in members if ad["launch_date"]), "unknown"),
        "lifecycle": bucket,
        "verified": bool(verified),
        "ads": members,
    }


def all_competitors(filters: Optional[dict] = None, path=None) -> list[dict]:
    """One filtered pass over candidates, grouped into deduplicated competitors."""
    schema_research.init_research_db(path)
    where, params = _ads_where(filters)
    with store.session(path) as conn:
        rows = [dict(row) for row in conn.execute(
            f"{AD_SELECT} WHERE {where} ORDER BY d.collected_at DESC, d.id DESC LIMIT 20000",
            params).fetchall()]
    ads = [_ad(row) for row in rows]
    evidence = _evidence_map([ad["id"] for ad in ads[:400]])
    for ad in ads:
        if ad["id"] in evidence:
            ad["evidence"] = evidence[ad["id"]]
    return _group(ads)


def refresh(path=None) -> int:
    """Rebuild the materialized competitor projection from live candidates."""
    schema_research.init_research_db(path)
    groups = all_competitors({}, path=path)
    stamp = _now()
    with store.session(path) as conn:
        for group in groups:
            conn.execute(
                "INSERT INTO competitors (competitor_key, advertiser, page_id, domain, country, "
                " shopify_detected, first_seen, last_seen, ads_discovered, ads_verified, ads_active, "
                " ads_inactive, ads_unverified, latest_launch, earliest_launch, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(competitor_key) DO UPDATE SET advertiser=excluded.advertiser, "
                " page_id=excluded.page_id, domain=excluded.domain, country=excluded.country, "
                " shopify_detected=excluded.shopify_detected, first_seen=excluded.first_seen, "
                " last_seen=excluded.last_seen, ads_discovered=excluded.ads_discovered, "
                " ads_verified=excluded.ads_verified, ads_active=excluded.ads_active, "
                " ads_inactive=excluded.ads_inactive, ads_unverified=excluded.ads_unverified, "
                " latest_launch=excluded.latest_launch, earliest_launch=excluded.earliest_launch, "
                " updated_at=excluded.updated_at",
                (group["key"], group["advertiser"], group["page_id"], group["domain"],
                 group["country"], group["shopify_detected"], group["first_seen"], group["last_seen"],
                 group["ads_discovered"], group["ads_verified"], group["ads_active"],
                 group["ads_inactive"], group["ads_unverified"], group["latest_launch"],
                 group["earliest_launch"], stamp))
        if groups:
            keys = [group["key"] for group in groups]
            placeholders = ",".join("?" for _ in keys)
            conn.execute(f"DELETE FROM competitors WHERE competitor_key NOT IN ({placeholders})", keys)
        else:
            conn.execute("DELETE FROM competitors")
        conn.commit()
    return len(groups)


SCALING_SCORE_SQL = ("(ads_active * 12 + ads_verified * 6 + ads_discovered * 2"
                     " + CASE WHEN shopify_detected > 0 THEN 25 ELSE 0 END)")


def scaling_score(row: dict) -> int:
    return (int(row.get("ads_active") or 0) * 12 + int(row.get("ads_verified") or 0) * 6
            + int(row.get("ads_discovered") or 0) * 2
            + (25 if row.get("shopify_detected") else 0))


SORTS = {
    "ads": "ads_discovered DESC, last_seen DESC",
    "scaling": f"{SCALING_SCORE_SQL} DESC, ads_active DESC, ads_verified DESC, ads_discovered DESC",
    "verified": "ads_verified DESC, ads_discovered DESC, ads_active DESC",
    "recent": "last_seen DESC, ads_discovered DESC",
    "name": "advertiser COLLATE NOCASE ASC",
    "domain": "domain COLLATE NOCASE ASC",
}


def list_competitors(filters: Optional[dict] = None, path=None) -> dict:
    filters = filters or {}
    refresh(path)
    where, params = ["1=1"], []
    term = str(filters.get("q") or "").strip()[:160]
    if term:
        like = f"%{term}%"
        where.append("(advertiser LIKE ? OR domain LIKE ? OR page_id LIKE ?)")
        params.extend([like, like, like])
    country = str(filters.get("country") or "").strip().upper()[:2]
    if country:
        where.append("country = ?")
        params.append(country)
    state = str(filters.get("status") or "all").lower()
    if state == "verified":
        where.append("ads_verified > 0")
    elif state == "unverified":
        where.append("ads_verified = 0")
    clause = " AND ".join(where)
    limit = max(1, min(100, int(filters.get("limit") or 25)))
    offset = max(0, int(filters.get("offset") or 0))
    order = SORTS.get(str(filters.get("sort") or "scaling"), SORTS["scaling"])
    with store.session(path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM competitors WHERE {clause}", params).fetchone()[0] or 0)
        rows = [dict(row) for row in conn.execute(
            f"SELECT * FROM competitors WHERE {clause} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset)).fetchall()]
        countries = [{"value": row["country"], "count": int(row["n"] or 0)} for row in conn.execute(
            "SELECT country, COUNT(*) n FROM competitors WHERE country <> '' GROUP BY 1 ORDER BY n DESC LIMIT 20")]
    for row in rows:
        row["lifecycle"] = lifecycle_bucket(row.get("latest_launch") or "")
        row["scaling_score"] = scaling_score(row)
        row["ads"] = []
    if rows:
        keys = [row["competitor_key"] for row in rows]
        placeholders = ",".join("?" for _ in keys)
        with store.session(path) as conn:
            ads = [dict(row) for row in conn.execute(
                f"{AD_SELECT} WHERE 1=1 ORDER BY d.collected_at DESC LIMIT 400").fetchall()]
        grouped = {group["key"]: group for group in _group([_ad(row) for row in ads])}
        for row in rows:
            match = grouped.get(row["competitor_key"])
            row["ads"] = (match or {}).get("ads", [])[:6]
    return {"competitors": rows, "total": total, "limit": limit, "offset": offset,
            "countries": countries, "filters": filters}


def competitor_detail(key: str, path=None) -> Optional[dict]:
    refresh(path)
    with store.session(path) as conn:
        row = conn.execute("SELECT * FROM competitors WHERE competitor_key=?", (str(key),)).fetchone()
    if not row:
        return None
    where, params = _ads_where({})
    with store.session(path) as conn:
        ads = [dict(item) for item in conn.execute(
            f"{AD_SELECT} WHERE {where} AND (CASE "
            " WHEN COALESCE(d.page_id,'') <> '' THEN 'page:' || d.page_id "
            " WHEN COALESCE(d.domain,'') <> '' THEN 'domain:' || lower(d.domain) "
            " ELSE 'name:' || lower(trim(d.advertiser)) || '|' || COALESCE(upper(d.country),'') END) = ? "
            "ORDER BY d.collected_at DESC LIMIT 500", (*params, str(key))).fetchall()]
    evidence = _evidence_map([item["id"] for item in ads[:400]])
    items = []
    for item in ads:
        ad = _ad(item)
        ad["evidence"] = evidence.get(ad["id"], {})
        items.append(ad)
    data = dict(row)
    data["lifecycle"] = lifecycle_bucket(data.get("latest_launch") or "")
    data["ads"] = items
    data["sources"] = sorted({ad["source"] for ad in items if ad["source"]})
    data["countries"] = sorted({ad["country"] for ad in items if ad["country"]})
    return data


def totals(path=None) -> dict:
    refresh(path)
    with store.session(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) competitors, "
            " SUM(CASE WHEN ads_verified > 0 THEN 1 ELSE 0 END) verified_competitors, "
            " COALESCE(SUM(ads_discovered),0) ads, COALESCE(SUM(ads_verified),0) verified, "
            " COALESCE(SUM(ads_active),0) active, COALESCE(SUM(ads_inactive),0) inactive, "
            " COALESCE(SUM(ads_unverified),0) unverified, COALESCE(SUM(shopify_detected),0) shopify, "
            " COUNT(DISTINCT CASE WHEN shopify_detected > 0 AND domain <> '' THEN domain END) shopify_stores "
            "FROM competitors").fetchone()
    data = dict(row)
    return {key: int(value or 0) for key, value in data.items()}


def _percent(part: int, whole: int) -> Optional[float]:
    if not whole:
        return None
    return round((part / whole) * 100, 1)


def build_report(filters: Optional[dict] = None, path=None) -> dict:
    """Aggregate competitor rows plus execution-independent metrics."""
    groups = all_competitors(filters or {}, path=path)
    lifecycle_counts = {NEW: 0, WINNING: 0, SCALING: 0, UNKNOWN: 0}
    ads_total = verified = active = inactive = unverified = 0
    for group in groups:
        for ad in group.get("ads") or []:
            if (ad.get("verification_status") == "META_VERIFIED" and ad.get("active") is True
                    and (ad.get("lifecycle") or {}).get("key") in lifecycle_counts):
                lifecycle_counts[ad["lifecycle"]["key"]] += 1
        ads_total += group["ads_discovered"]
        verified += group["ads_verified"]
        active += group["ads_active"]
        inactive += group["ads_inactive"]
        unverified += group["ads_unverified"]
    shopify_domains = {group["domain"] for group in groups
                       if group.get("shopify_detected") and group.get("domain")}
    return {
        "competitors": groups,
        "totals": {
            "competitors": len(groups),
            "verified_competitors": sum(1 for group in groups if group["ads_verified"]),
            "ads": ads_total,
            "verified": verified,
            "active": active,
            "inactive": inactive,
            "unverified": unverified,
            "shopify_stores": len(shopify_domains),
            "verification_rate": _percent(verified, ads_total),
            "lifecycle": lifecycle_counts,
        },
    }


def lifecycle_breakdown(groups: Iterable[dict]) -> list[dict]:
    """Ad and competitor totals per lifecycle bucket, for the report tabs."""
    ads = {NEW: 0, WINNING: 0, SCALING: 0, UNKNOWN: 0}
    verified = {NEW: 0, WINNING: 0, SCALING: 0, UNKNOWN: 0}
    competitors_count = {NEW: 0, WINNING: 0, SCALING: 0, UNKNOWN: 0}
    for group in groups:
        group_key = group["lifecycle"]["key"]
        active_in_bucket = False
        for ad in group.get("ads") or []:
            if ad.get("verification_status") == "META_VERIFIED" and ad.get("active") is True:
                key = (ad.get("lifecycle") or {}).get("key") or group_key
                if key in ads:
                    ads[key] += 1
                    verified[key] += 1
                    active_in_bucket = True
        if active_in_bucket:
            competitors_count[group_key] = competitors_count.get(group_key, 0) + 1
    return [{"key": key, "label": LIFECYCLE_LABELS[key], "short": LIFECYCLE_SHORT[key],
             "tone": LIFECYCLE_TONES[key], "count": ads[key], "verified": verified[key],
             "competitors": competitors_count[key]}
            for key in (NEW, WINNING, SCALING, UNKNOWN)]


def pages(n: int, size: int) -> int:
    return max(1, math.ceil(max(0, n) / max(1, size)))
