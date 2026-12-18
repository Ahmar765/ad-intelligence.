"""Multi-source discovery, verification queue, verified library and exports.

Stage 1 writes candidates only. Stage 2 decides which candidates may enter the
verified library. The two services run in independent threads with their own
job claims, so a slow Meta verification never blocks discovery and a failing
provider never stops the other providers.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import threading
import time
import uuid
from typing import Any, Iterable, Optional

from . import ai, config as intel_config, intel, jobs as job_store, matching, schema_multi, store, workflows
from .sources import (
    APPROVAL_REQUIRED,
    AVAILABLE,
    NOT_CONFIGURED,
    UNAVAILABLE,
    catalog,
    get_connector,
)

ADS_SOURCES = ("meta", "tiktok", "google_ads", "pinterest")
MAX_COUNTRIES = 12
MAX_LIMIT = 2000
MAX_KEYWORDS = 12

STATUS_LABELS = {
    "PENDING": "Pending",
    "PROCESSING": "Processing",
    "META_VERIFIED": "Meta verified",
    "MATCH_CANDIDATE": "Match candidate",
    "REVIEW_REQUIRED": "Review required",
    "UNMATCHED": "Unmatched",
    "META_ENDED": "Ended on Meta",
    "SOURCE_UNAVAILABLE": "Source unavailable",
    "RATE_LIMITED": "Rate limited",
    "VERIFICATION_FAILED": "Verification failed",
    "NEEDS_RE_VERIFICATION": "Needs re-verification",
}

STATUS_TONES = {
    "PENDING": "warn",
    "PROCESSING": "warn",
    "META_VERIFIED": "ok",
    "MATCH_CANDIDATE": "warn",
    "REVIEW_REQUIRED": "warn",
    "UNMATCHED": "bad",
    "META_ENDED": "neutral",
    "SOURCE_UNAVAILABLE": "bad",
    "RATE_LIMITED": "bad",
    "VERIFICATION_FAILED": "bad",
    "NEEDS_RE_VERIFICATION": "warn",
}


def _now() -> str:
    return schema_multi.now_iso()


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def normalize_countries(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        text = ",".join(str(item) for item in value)
    else:
        text = str(value or "")
    out = []
    for token in re.split(r"[\s,;|]+", text.upper()):
        token = re.sub(r"[^A-Z]", "", token)
        if len(token) == 2 and token not in out:
            out.append(token)
    return out


def validate_request(payload: dict) -> tuple[Optional[dict], list[str]]:
    errors: list[str] = []
    mode = str(payload.get("mode") or "scan").strip().lower()
    if mode not in ("estimate", "scan"):
        mode = "scan"
    query = str(payload.get("query") or payload.get("advertiser") or "").strip()[:160]
    if not query and not payload.get("page_ids"):
        errors.append("Enter a keyword or advertiser to discover advertisements.")
    countries = normalize_countries(payload.get("countries") or payload.get("country") or "US")
    if not countries:
        errors.append("Give at least one two-letter country code.")
    if len(countries) > MAX_COUNTRIES:
        errors.append(f"Choose no more than {MAX_COUNTRIES} countries.")
    raw_limit = payload.get("target_ads_per_country")
    if raw_limit is None:
        raw_limit = payload.get("max_calls")
    if raw_limit is None:
        raw_limit = payload.get("limit")
    try:
        limit = int(raw_limit or 40)
    except (TypeError, ValueError):
        limit = 0
    if not 1 <= limit <= MAX_LIMIT:
        errors.append(f"Result limit must be between 1 and {MAX_LIMIT}.")
    raw_keywords = payload.get("keywords") or []
    if isinstance(raw_keywords, str):
        raw_keywords = [item for item in re.split(r"[\n,;|]+", raw_keywords) if item.strip()]
    keywords = []
    for item in raw_keywords if isinstance(raw_keywords, (list, tuple)) else []:
        value = str(item).strip()[:160]
        if value and value not in keywords:
            keywords.append(value)
    if len(keywords) > MAX_KEYWORDS:
        errors.append(f"Choose no more than {MAX_KEYWORDS} extra keywords.")
    queries = ([query] if query else []) + [item for item in keywords if item != query]
    raw_sources = payload.get("sources") or payload.get("source") or "meta"
    if isinstance(raw_sources, str):
        sources = [item.strip().lower() for item in re.split(r"[,\s]+", raw_sources) if item.strip()]
    else:
        sources = [str(item).strip().lower() for item in raw_sources if str(item).strip()]
    known = {connector.provider_id for connector in catalog.registry().values()
             if connector.kind == "ads"}
    sources = [source for source in sources if source] or ["meta"]
    for source in sources:
        if source not in known:
            errors.append(f"{source}: unknown discovery source.")
    page_ids = payload.get("page_ids") or []
    if isinstance(page_ids, str):
        page_ids = [item for item in re.split(r"[\s,;|]+", page_ids) if item]
    page_ids = [re.sub(r"\D", "", str(item)) for item in page_ids if re.sub(r"\D", "", str(item))][:10]
    if errors:
        return None, errors
    completed = payload.get("completed_targets") or []
    if isinstance(completed, str):
        completed = [item for item in completed.split(",") if item.strip()]
    completed = [str(item)[:240] for item in completed if str(item).strip()][:400]
    date_from = str(payload.get("date_from") or "")[:10]
    date_to = str(payload.get("date_to") or "")[:10]
    if not date_from or not date_to:
        today = dt.date.today()
        if not date_to:
            date_to = today.isoformat()
        if not date_from:
            date_from = (today - dt.timedelta(days=6)).isoformat()
    return {
        "mode": mode,
        "query": query,
        "queries": queries,
        "keywords": keywords,
        "countries": countries,
        "limit": limit,
        "sources": sources,
        "page_ids": page_ids,
        "date_from": date_from,
        "date_to": date_to,
        "completed_targets": completed,
        "resume": bool(payload.get("resume")),
    }, []


# ---------------------------------------------------------------- persistence
def persist_candidates(records: Iterable[dict], job_id: str = "") -> tuple[dict, list[str]]:
    schema_multi.init_multi_db()
    stats = {"inserted": 0, "updated": 0, "duplicate": 0, "invalid": 0, "queried": 0}
    ids: list[str] = []
    observations: list[tuple] = []
    queued_rows: list[tuple] = []
    stamp = _now()
    with store.session() as conn:
        for record in records:
            source = str(record.get("source") or "").strip().lower()
            source_ad_id = str(record.get("source_ad_id") or "").strip()
            if not source or not source_ad_id:
                stats["invalid"] += 1
                continue
            advertiser = str(record.get("advertiser") or "").strip()[:300]
            text = str(record.get("ad_text") or "")
            domain = str(record.get("domain") or matching.domain_of(record.get("landing_url") or ""))
            fp = matching.fingerprint(source, source_ad_id, advertiser, text, domain,
                                      str(record.get("media_url") or ""))
            existing = conn.execute(
                "SELECT id FROM discovered_ads WHERE source=? AND source_ad_id=?",
                (source, source_ad_id)).fetchone()
            cid = str(existing["id"]) if existing else schema_multi.candidate_id(source, source_ad_id)
            platforms = record.get("publisher_platforms") or []
            payload = {
                "source": source,
                "source_ad_id": source_ad_id,
                "source_url": str(record.get("source_url") or "")[:1000],
                "advertiser": advertiser,
                "page_id": str(record.get("page_id") or "")[:80],
                "brand": str(record.get("brand") or advertiser)[:300],
                "country": str(record.get("scan_country") or record.get("country") or "").upper()[:3],
                "ad_text": text[:4000],
                "headline": str(record.get("headline") or "")[:300],
                "cta": str(record.get("cta") or "")[:120],
                "landing_url": str(record.get("landing_url") or "")[:1000],
                "domain": domain[:200],
                "format": str(record.get("format") or "").upper()[:40],
                "media_url": str(record.get("media_url") or "")[:1000],
                "publisher_platforms": json.dumps([str(item) for item in platforms][:10]),
                "published_at": str(record.get("published_at") or "")[:40],
                "fingerprint": fp,
                "meta_ad_id": str(record.get("meta_ad_id") or "") if source == "meta" else "",
            }
            if existing:
                conn.execute(
                    "UPDATE discovered_ads SET advertiser=?, brand=?, country=?, ad_text=?, headline=?, "
                    " cta=?, landing_url=?, domain=?, format=?, media_url=?, publisher_platforms=?, "
                    " published_at=?, fingerprint=?, updated_at=?, "
                    " meta_ad_id=CASE WHEN ?<>'' THEN ? ELSE meta_ad_id END WHERE id=?",
                    (payload["advertiser"], payload["brand"], payload["country"], payload["ad_text"],
                     payload["headline"], payload["cta"], payload["landing_url"], payload["domain"],
                     payload["format"], payload["media_url"], payload["publisher_platforms"],
                     payload["published_at"], fp, stamp, payload["meta_ad_id"], payload["meta_ad_id"], cid))
                stats["updated"] += 1
            else:
                duplicate = conn.execute(
                    "SELECT id FROM discovered_ads WHERE fingerprint=? AND source=?",
                    (fp, source)).fetchone()
                if duplicate:
                    cid = str(duplicate["id"])
                    conn.execute("UPDATE discovered_ads SET updated_at=? WHERE id=?", (stamp, cid))
                    stats["duplicate"] += 1
                else:
                    conn.execute(
                        "INSERT INTO discovered_ads (id, source, source_ad_id, source_url, advertiser, page_id, "
                        " brand, country, ad_text, headline, cta, landing_url, domain, format, media_url, "
                        " publisher_platforms, published_at, collected_at, job_id, fingerprint, raw_json, "
                        " verification_status, confidence, updated_at, meta_ad_id) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, source, source_ad_id, payload["source_url"], payload["advertiser"],
                         payload["page_id"], payload["brand"], payload["country"], payload["ad_text"],
                         payload["headline"], payload["cta"], payload["landing_url"], payload["domain"],
                         payload["format"], payload["media_url"], payload["publisher_platforms"],
                         payload["published_at"], stamp, job_id, fp,
                         json.dumps(record.get("raw") or {})[:20000], "PENDING", 0.0, stamp,
                         payload["meta_ad_id"]))
                    stats["inserted"] += 1
                    queued_rows.append((cid, "PENDING", 0, 0, stamp, stamp))
                if not existing and cid not in ids:
                    conn.execute(
                        "INSERT OR REPLACE INTO ad_fingerprints (discovered_id, fingerprint, text_hash, created_at) "
                        "VALUES (?,?,?,?)", (cid, fp,
                                             matching.normalize_text(text)[:200], stamp))
            if cid not in ids:
                ids.append(cid)
            observations.append((cid, stamp, job_id, json.dumps({
                "source_ad_id": source_ad_id, "advertiser": advertiser,
                "verification_queue": "PENDING"})[:3000]))
        # Batched writes: one round trip for the queue and one for observations.
        if queued_rows:
            conn.executemany(
                "INSERT OR IGNORE INTO verification_queue (discovered_id, status, priority, attempts, "
                " created_at, updated_at) VALUES (?,?,?,?,?,?)", queued_rows)
        if observations:
            conn.executemany(
                "INSERT INTO ad_source_observations (discovered_id, observed_at, job_id, payload) "
                "VALUES (?,?,?,?)", observations)
        conn.commit()
    touched = {(record.get("source") or "") for record in []}
    return stats, ids


def candidate_ids_for_job(job_id: str) -> list[str]:
    """Every candidate this discovery job produced or refreshed."""
    schema_multi.init_multi_db()
    with store.session() as conn:
        rows = conn.execute(
            "SELECT DISTINCT discovered_id FROM ad_source_observations WHERE job_id=? "
            "UNION SELECT id FROM discovered_ads WHERE job_id=?", (job_id, job_id)).fetchall()
    return [str(row[0]) for row in rows if row[0]]


def unverified_ids(ids: Iterable[str]) -> list[str]:
    """Only the candidates that still need a Meta check."""
    wanted = [str(item).strip() for item in (ids or []) if str(item).strip()][:500]
    if not wanted:
        return []
    placeholders = ",".join("?" for _ in wanted)
    with store.session() as conn:
        rows = conn.execute(
            f"SELECT id FROM discovered_ads WHERE id IN ({placeholders}) "
            "AND COALESCE(verification_status, 'PENDING') <> 'META_VERIFIED'", wanted).fetchall()
    return [str(row[0]) for row in rows]


def candidates_for_verification(ids: Optional[Iterable[str]] = None,
                                limit: Optional[int] = None) -> list[dict]:
    """Load candidates for Stage 2, oldest unverified first.

    With no ids, the pending queue is used. A candidate that is already
    META_VERIFIED is skipped unless it is named explicitly, so a re-run never
    rewrites a proof for no reason.
    """
    schema_multi.init_multi_db()
    wanted = [str(item).strip() for item in (ids or []) if str(item).strip()]
    rows: list[Any] = []
    with store.session() as conn:
        if wanted:
            placeholders = ",".join("?" for _ in wanted[:500])
            rows = conn.execute(
                f"SELECT * FROM discovered_ads WHERE id IN ({placeholders}) "
                "ORDER BY collected_at ASC", wanted[:500]).fetchall()
        else:
            rows = conn.execute(
                "SELECT d.* FROM discovered_ads d JOIN verification_queue q ON q.discovered_id=d.id "
                "WHERE q.status IN ('PENDING','PROCESSING','NEEDS_RE_VERIFICATION','RATE_LIMITED',"
                "'VERIFICATION_FAILED') ORDER BY d.collected_at ASC LIMIT ?",
                (max(1, min(500, int(limit or 100))),)).fetchall()
    return [_candidate(row) for row in rows]


def enqueue_candidates(ids: Iterable[str]) -> int:
    stamp = _now()
    queued = 0
    with store.session() as conn:
        for cid in ids:
            row = conn.execute("SELECT verification_status FROM discovered_ads WHERE id=?", (cid,)).fetchone()
            if not row or str(row["verification_status"]) == "META_VERIFIED":
                continue
            cursor = conn.execute(
                "INSERT OR IGNORE INTO verification_queue (discovered_id, status, priority, attempts, "
                " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (cid, "PENDING", 0, 0, stamp, stamp))
            queued += max(0, cursor.rowcount)
        conn.commit()
    return queued


# ---------------------------------------------------------------- queries
def _candidate(row: Any) -> dict:
    data = dict(row)
    data["publisher_platforms"] = _json(data.get("publisher_platforms")) or []
    data["scan_country"] = str(data.get("country") or "").upper()[:2]
    data["advertiser_origin_country"] = str(data.get("advertiser_origin_country") or "").upper()[:2]
    data["match_summary"] = _json(data.get("match_summary")) or {}
    data["raw_json"] = _json(data.get("raw_json")) or {}
    data["status_label"] = STATUS_LABELS.get(data.get("verification_status"), data.get("verification_status"))
    data["status_tone"] = STATUS_TONES.get(data.get("verification_status"), "warn")
    data["confidence"] = round(float(data.get("confidence") or 0), 3)
    return data


def get_candidate(candidate_id: str) -> Optional[dict]:
    schema_multi.init_multi_db()
    with store.session() as conn:
        row = conn.execute("SELECT * FROM discovered_ads WHERE id=?", (str(candidate_id),)).fetchone()
        queue = conn.execute("SELECT * FROM verification_queue WHERE discovered_id=?",
                             (str(candidate_id),)).fetchone()
    if not row:
        return None
    candidate = _candidate(row)
    candidate["queue"] = dict(queue) if queue else None
    return candidate


def _candidate_where(filters: dict) -> tuple[str, list[Any]]:
    where, params = ["1=1"], []
    term = str(filters.get("q") or "").strip()[:160]
    if term:
        like = f"%{term}%"
        where.append("(advertiser LIKE ? OR ad_text LIKE ? OR headline LIKE ? OR source_ad_id LIKE ? "
                     "OR meta_ad_id LIKE ? OR landing_url LIKE ? OR page_id LIKE ?)")
        params.extend([like] * 7)
    source = str(filters.get("source") or "all").lower()
    if source and source != "all":
        where.append("source = ?")
        params.append(source)
    status = str(filters.get("status") or "all").upper()
    if status and status != "ALL":
        if status == "PENDING":
            where.append("verification_status IN ('PENDING','PROCESSING','NEEDS_RE_VERIFICATION')")
        elif status == "FAILED":
            where.append("verification_status IN ('VERIFICATION_FAILED','SOURCE_UNAVAILABLE','RATE_LIMITED')")
        else:
            where.append("verification_status = ?")
            params.append(status)
    countries = normalize_countries(filters.get("countries") or filters.get("country"))
    if countries:
        where.append(f"country IN ({','.join('?' for _ in countries)})")
        params.extend(countries)
    window = str(filters.get("window") or "all")
    if window not in ("", "all"):
        try:
            days = int(window)
        except ValueError:
            days = 0
        if days:
            where.append("COALESCE(collected_at, '') >= ?")
            params.append((dt.date.today() - dt.timedelta(days=days)).isoformat())
    ids = [item.strip() for item in str(filters.get("ids") or "").replace(";", ",").split(",") if item.strip()][:100]
    if ids:
        where.append(f"id IN ({','.join('?' for _ in ids)})")
        params.extend(ids)
    return " AND ".join(where), params


def list_candidates(filters: Optional[dict] = None) -> dict:
    schema_multi.init_multi_db()
    filters = filters or {}
    where, params = _candidate_where(filters)
    limit = max(1, min(200, int(filters.get("limit") or 24)))
    offset = max(0, int(filters.get("offset") or 0))
    order = "collected_at DESC, id DESC" if str(filters.get("sort") or "newest") != "oldest" \
        else "collected_at ASC, id ASC"
    with store.session() as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM discovered_ads WHERE {where}", params).fetchone()[0] or 0)
        rows = conn.execute(
            f"SELECT d.*, q.status AS queue_status, q.attempts AS attempts "
            f"FROM discovered_ads d LEFT JOIN verification_queue q ON q.discovered_id = d.id "
            f"WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset)).fetchall()
        by_source = [{"source": row["source"], "count": int(row["n"] or 0)} for row in conn.execute(
            f"SELECT source, COUNT(*) n FROM discovered_ads WHERE {where} GROUP BY source ORDER BY n DESC",
            params)]
        by_status = [{"status": row["verification_status"], "count": int(row["n"] or 0)}
                     for row in conn.execute(
                         f"SELECT verification_status, COUNT(*) n FROM discovered_ads WHERE {where} "
                         "GROUP BY 1 ORDER BY n DESC", params)]
        countries = [{"value": row["country"], "count": int(row["n"] or 0)} for row in conn.execute(
            f"SELECT country, COUNT(*) n FROM discovered_ads WHERE {where} AND country != '' "
            "GROUP BY 1 ORDER BY n DESC LIMIT 20", params)]
    return {"candidates": [_candidate(row) for row in rows], "total": total, "limit": limit,
            "offset": offset, "facets": {"sources": by_source, "statuses": by_status,
                                         "countries": countries}}


def candidate_detail(candidate_id: str) -> Optional[dict]:
    candidate = get_candidate(candidate_id)
    if not candidate:
        return None
    with store.session() as conn:
        queue = conn.execute("SELECT * FROM verification_queue WHERE discovered_id=?",
                             (candidate_id,)).fetchone()
        matches = [dict(row) for row in conn.execute(
            "SELECT * FROM meta_matches WHERE discovered_id=? ORDER BY created_at DESC, id DESC LIMIT 20",
            (candidate_id,))]
        evidence = [dict(row) for row in conn.execute(
            "SELECT * FROM verification_evidence WHERE discovered_id=? ORDER BY checked_at DESC, id DESC LIMIT 40",
            (candidate_id,))]
        observations = [dict(row) for row in conn.execute(
            "SELECT observed_at, job_id, payload FROM ad_source_observations WHERE discovered_id=? "
            "ORDER BY observed_at DESC LIMIT 20", (candidate_id,))]
        meta_row = conn.execute("SELECT * FROM ads WHERE ad_archive_id=?",
                                (candidate.get("meta_ad_id") or "",)).fetchone()
        checkpoints = [dict(row) for row in conn.execute(
            "SELECT node, created_at FROM workflow_checkpoints WHERE thread_id LIKE ? "
            "ORDER BY id DESC LIMIT 12", (f"verify:%{candidate_id}",))]
    for match in matches:
        match["signals"] = _json(match.get("signals")) or []
    for item in evidence:
        item["signals"] = _json(item.get("signals")) or []
        item["comparison"] = _json(item.get("comparison")) or {}
        item["status_label"] = STATUS_LABELS.get(item.get("status"), item.get("status"))
        item["status_tone"] = STATUS_TONES.get(item.get("status"), "warn")
    for item in observations:
        item["payload"] = _json(item.get("payload")) or {}
    candidate.update({
        "queue": dict(queue) if queue else None,
        "matches": matches,
        "evidence": evidence,
        "observations": observations,
        "meta": intel.present(dict(meta_row)) if meta_row else None,
        "latest_match": matches[0] if matches else (candidate.get("match_summary") or {}),
        "checkpoints": checkpoints,
    })
    provider = get_connector(candidate.get("source"))
    if provider:
        info = provider.info()
        candidate["provider"] = {
            "provider_id": info.provider_id, "name": info.name, "status": info.status,
            "notes": info.notes, "access_method": info.access_method,
        }
    return candidate


# ---------------------------------------------------------------- verified library
VERIFIED_SORTS = {
    "newest": "COALESCE(a.start_date, '') DESC, d.collected_at DESC",
    "verified": "COALESCE(d.verified_at, '') DESC",
    "longest": "COALESCE(a.days_active, 0) DESC",
    "advertiser": "a.page_name COLLATE NOCASE ASC",
    "score": "COALESCE(d.confidence, 0) DESC, COALESCE(a.days_active, 0) DESC",
    "oldest": "COALESCE(a.start_date, '') ASC",
}


def verified_where(filters: dict) -> tuple[str, list[Any]]:
    where = ["d.verification_status = 'META_VERIFIED'", "a.ad_archive_id IS NOT NULL"]
    params: list[Any] = []
    term = str(filters.get("q") or "").strip()[:160]
    if term:
        like = f"%{term}%"
        where.append("(d.advertiser LIKE ? OR a.page_name LIKE ? OR a.ad_body LIKE ? OR d.ad_text LIKE ? "
                     "OR d.meta_ad_id LIKE ? OR d.source_ad_id LIKE ? OR d.landing_url LIKE ? "
                     "OR a.landing_url LIKE ? OR d.headline LIKE ?)")
        params.extend([like] * 9)
    countries = normalize_countries(filters.get("countries") or filters.get("country"))
    if countries:
        where.append(f"d.country IN ({','.join('?' for _ in countries)})")
        params.extend(countries)
    window = str(filters.get("window") or "all")
    if window not in ("", "all"):
        try:
            days = int(window)
        except ValueError:
            days = 0
        if days:
            where.append("COALESCE(a.last_seen_date, '') >= ?")
            params.append((dt.date.today() - dt.timedelta(days=days)).isoformat())
    if filters.get("date_from"):
        where.append("COALESCE(a.last_seen_date, '') >= ?")
        params.append(str(filters["date_from"])[:10])
    if filters.get("date_to"):
        where.append("COALESCE(a.last_seen_date, '') <= ?")
        params.append(str(filters["date_to"])[:10])
    if filters.get("verified_from"):
        where.append("COALESCE(d.verified_at, '') >= ?")
        params.append(str(filters["verified_from"])[:10])
    if filters.get("verified_to"):
        where.append("substr(COALESCE(d.verified_at, ''), 1, 10) <= ?")
        params.append(str(filters["verified_to"])[:10])
    status = str(filters.get("status") or "all").lower()
    if status == "active":
        where.append("a.verification_status = ?")
        params.append("DIRECT_META_VERIFIED")
    elif status == "inactive":
        where.append("a.verification_status = ?")
        params.append("ENDED")
    creative = str(filters.get("format") or "all").upper()
    if creative not in ("", "ALL"):
        if creative == "CAROUSEL":
            where.append("UPPER(COALESCE(d.format, a.display_format, '')) IN ('CAROUSEL','DCO')")
        elif creative == "UNKNOWN":
            where.append("UPPER(COALESCE(d.format, a.display_format, '')) NOT IN ('IMAGE','VIDEO','CAROUSEL','DCO')")
        else:
            where.append("UPPER(COALESCE(d.format, a.display_format, '')) = ?")
            params.append(creative)
    platform = str(filters.get("platform") or "all").lower()
    if platform not in ("", "all"):
        where.append("LOWER(a.publisher_platforms) LIKE ?")
        params.append(f"%{platform}%")
    if filters.get("page_id"):
        where.append("a.page_id = ?")
        params.append(str(filters["page_id"]))
    if filters.get("page_name"):
        where.append("a.page_name LIKE ?")
        params.append(f"%{str(filters['page_name'])[:120]}%")
    if filters.get("domain"):
        where.append("(LOWER(d.landing_url) LIKE ? OR LOWER(a.landing_url) LIKE ?)")
        dom = str(filters["domain"]).lower()[:120]
        params.extend([f"%{dom}%", f"%{dom}%"])
    if filters.get("source") and str(filters["source"]) not in ("", "all"):
        where.append("d.source = ?")
        params.append(str(filters["source"]).lower())
    if filters.get("lifecycle") and str(filters["lifecycle"]).lower() not in ("", "all"):
        bucket = str(filters["lifecycle"]).lower()
        days_expr = "COALESCE(a.days_active, CAST(julianday('now') - julianday(a.start_date) AS INTEGER), 0)"
        if bucket == "new":
            where.append(f"{days_expr} BETWEEN 0 AND 4")
        elif bucket == "winning":
            where.append(f"{days_expr} BETWEEN 5 AND 12")
        elif bucket == "scaling":
            where.append(f"{days_expr} > 12")
    if filters.get("shopify") in (True, "1", "true", "yes", "on", 1):
        where.append("COALESCE(a.shopify_detected, 0) = 1")
    return " AND ".join(where), params


def verified_library(filters: Optional[dict] = None) -> dict:
    schema_multi.init_multi_db()
    filters = filters or {}
    where, params = verified_where(filters)
    limit = max(1, min(200, int(filters.get("limit") or 24)))
    offset = max(0, int(filters.get("offset") or 0))
    order = VERIFIED_SORTS.get(str(filters.get("sort") or "newest"), VERIFIED_SORTS["newest"])
    with store.session() as conn:
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM discovered_ads d JOIN ads a ON a.ad_archive_id = d.meta_ad_id "
            f"WHERE {where}", params).fetchone()[0] or 0)
        rows = conn.execute(
            f"SELECT a.*, d.id AS candidate_id, d.source AS discovery_source, d.verified_at AS discovery_verified_at, "
            f"       d.confidence AS match_confidence, d.advertiser AS origin_advertiser, d.source_url AS source_url "
            f"FROM discovered_ads d JOIN ads a ON a.ad_archive_id = d.meta_ad_id "
            f"WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset)).fetchall()
        countries = [{"value": row["country"], "count": int(row["n"] or 0)} for row in conn.execute(
            f"SELECT d.country, COUNT(*) n FROM discovered_ads d JOIN ads a ON a.ad_archive_id=d.meta_ad_id "
            f"WHERE {where} AND d.country != '' GROUP BY 1 ORDER BY n DESC", params)]
        formats = []
        for row in conn.execute(
                f"SELECT UPPER(COALESCE(d.format, a.display_format, 'UNKNOWN')) fmt, COUNT(*) n "
                f"FROM discovered_ads d JOIN ads a ON a.ad_archive_id=d.meta_ad_id WHERE {where} "
                "GROUP BY 1 ORDER BY n DESC", params):
            formats.append({"value": "CAROUSEL" if row["fmt"] == "DCO" else (row["fmt"] or "UNKNOWN"),
                            "count": int(row["n"] or 0)})
        sources = [{"value": row["source"], "count": int(row["n"] or 0)} for row in conn.execute(
            f"SELECT d.source, COUNT(*) n FROM discovered_ads d JOIN ads a ON a.ad_archive_id=d.meta_ad_id "
            f"WHERE {where} GROUP BY 1 ORDER BY n DESC", params)]
    ads = []
    for row in rows:
        item = intel.present(dict(row))
        item["meta_ad_id"] = row["ad_archive_id"]
        item["candidate_id"] = row["candidate_id"]
        item["discovery_source"] = row["discovery_source"]
        item["discovery_verified_at"] = row["discovery_verified_at"]
        item["match_confidence"] = round(float(row["match_confidence"] or 0), 3)
        item["origin_advertiser"] = row["origin_advertiser"] or ""
        item["source_url"] = row["source_url"] or item.get("meta_ad_library_url")
        ads.append(item)
    return {"ads": ads, "total": total, "limit": limit, "offset": offset,
            "sort": str(filters.get("sort") or "newest"),
            "facets": {"countries": countries, "formats": formats, "sources": sources}}


# ---------------------------------------------------------------- queue
QUEUE_TABS = {
    "all": "",
    "pending": "q.status IN ('PENDING','PROCESSING','NEEDS_RE_VERIFICATION')",
    "processing": "q.status = 'PROCESSING'",
    "candidate": "q.status = 'MATCH_CANDIDATE'",
    "review": "q.status = 'REVIEW_REQUIRED'",
    "failed": "q.status IN ('VERIFICATION_FAILED','SOURCE_UNAVAILABLE','RATE_LIMITED')",
    "unmatched": "q.status = 'UNMATCHED'",
    "verified": "q.status = 'META_VERIFIED'",
}


def queue_list(tab: str = "pending", limit: int = 24, offset: int = 0, q: str = "") -> dict:
    schema_multi.init_multi_db()
    clause = QUEUE_TABS.get(str(tab or "pending").lower(), QUEUE_TABS["all"])
    where, params = ["1=1"], []
    if clause:
        where.append(clause)
    if q:
        like = f"%{q[:120]}%"
        where.append("(d.advertiser LIKE ? OR d.source_ad_id LIKE ? OR d.meta_ad_id LIKE ?)")
        params.extend([like, like, like])
    condition = " AND ".join(where)
    with store.session() as conn:
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM verification_queue q JOIN discovered_ads d ON d.id=q.discovered_id "
            f"WHERE {condition}", params).fetchone()[0] or 0)
        rows = conn.execute(
            f"SELECT d.*, q.status AS queue_status, q.attempts AS attempts, q.last_error AS queue_error, "
            f"       q.updated_at AS queue_updated_at "
            f"FROM verification_queue q JOIN discovered_ads d ON d.id=q.discovered_id "
            f"WHERE {condition} ORDER BY q.priority DESC, d.collected_at DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(200, limit)), max(0, offset))).fetchall()
        counts = {row["status"]: int(row["n"] or 0) for row in conn.execute(
            "SELECT status, COUNT(*) n FROM verification_queue GROUP BY 1")}
    return {"rows": [_candidate(row) for row in rows], "total": total, "tab": tab,
            "limit": limit, "offset": offset, "counts": counts}


def queue_counts() -> dict:
    schema_multi.init_multi_db()
    with store.session() as conn:
        counts = {row["status"]: int(row["n"] or 0) for row in conn.execute(
            "SELECT status, COUNT(*) n FROM verification_queue GROUP BY 1")}
        total = int(conn.execute("SELECT COUNT(*) FROM verification_queue").fetchone()[0] or 0)
        verified = int(conn.execute(
            "SELECT COUNT(*) FROM discovered_ads WHERE verification_status='META_VERIFIED'"
        ).fetchone()[0] or 0)
    return {"total": total, "by_status": counts,
            "pending": sum(counts.get(key, 0) for key in ("PENDING", "PROCESSING", "NEEDS_RE_VERIFICATION")),
            "review": sum(counts.get(key, 0) for key in ("MATCH_CANDIDATE", "REVIEW_REQUIRED")),
            "failed": sum(counts.get(key, 0) for key in
                          ("VERIFICATION_FAILED", "SOURCE_UNAVAILABLE", "RATE_LIMITED")),
            "verified": verified, "unmatched": counts.get("UNMATCHED", 0)}


def claim_queue(ids: Optional[list[str]] = None, limit: int = 10) -> list[dict]:
    schema_multi.init_multi_db()
    stamp = _now()
    claimed: list[dict] = []
    with store.session() as conn:
        if ids:
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT d.* FROM discovered_ads d JOIN verification_queue q ON q.discovered_id=d.id "
                f"WHERE d.id IN ({placeholders}) ORDER BY d.collected_at DESC", tuple(ids)).fetchall()
        else:
            rows = conn.execute(
                "SELECT d.* FROM discovered_ads d JOIN verification_queue q ON q.discovered_id=d.id "
                "WHERE q.status IN ('PENDING','NEEDS_RE_VERIFICATION','RATE_LIMITED','VERIFICATION_FAILED',"
                "'MATCH_CANDIDATE','REVIEW_REQUIRED') ORDER BY q.priority DESC, d.collected_at DESC LIMIT ?",
                (max(1, min(50, limit)),)).fetchall()
        for row in rows:
            cid = str(row["id"])
            conn.execute(
                "INSERT OR IGNORE INTO verification_queue (discovered_id, status, priority, attempts, "
                " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (cid, "PENDING", 0, 0, stamp, stamp))
            conn.execute(
                "UPDATE verification_queue SET status='PROCESSING', attempts=attempts+1, claimed_at=?, "
                " updated_at=?, last_error='' WHERE discovered_id=?", (stamp, stamp, cid))
            claimed.append(_candidate(row))
        conn.commit()
    return claimed


def apply_verification(candidate_id: str, *, status: str, score: float, signals: list[dict],
                       reasons: list[str], meta_row: Optional[dict], meta_ad_id: str,
                       method: str, response_status: str, error: str, job_id: str,
                       candidate: Optional[dict] = None, latency_ms: int = 0,
                       rescore: bool = True) -> None:
    schema_multi.init_multi_db()
    candidate = candidate or get_candidate(candidate_id) or {}
    stamp = _now()
    status = str(status or "VERIFICATION_FAILED").upper()
    if status not in STATUS_LABELS:
        status = "VERIFICATION_FAILED"
    summary = {"decision": status, "score": round(float(score or 0), 4), "signals": signals,
               "reasons": reasons, "meta_ad_id": meta_ad_id or ""}
    with store.session() as conn:
        conn.execute(
            "UPDATE discovered_ads SET verification_status=?, confidence=?, meta_ad_id=CASE WHEN ? != '' "
            "THEN ? ELSE meta_ad_id END, verified_at=CASE WHEN ?='META_VERIFIED' THEN ? ELSE verified_at END, "
            "match_summary=?, updated_at=? WHERE id=?",
            (status, float(score or 0), meta_ad_id, meta_ad_id, status, stamp,
             json.dumps(summary)[:6000], stamp, candidate_id))
        if meta_row and status == "META_VERIFIED":
            _upsert_verified_meta(conn, meta_row, candidate, stamp)
        conn.execute(
            "INSERT INTO meta_matches (discovered_id, meta_ad_id, score, decision, signals, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (candidate_id, meta_ad_id, float(score or 0), status, json.dumps(signals)[:6000], stamp))
        conn.execute(
            "INSERT INTO verification_evidence (discovered_id, meta_ad_id, checked_at, status, method, "
            " response_status, signals, comparison, error, job_id, latency_ms) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (candidate_id, meta_ad_id, stamp, status, method[:80], str(response_status)[:20],
             json.dumps(signals)[:6000], json.dumps({"reasons": reasons, "score": score})[:4000],
             str(error or "")[:800], job_id, max(0, int(latency_ms or 0))))
        conn.execute(
            "UPDATE verification_queue SET status=?, finished_at=?, updated_at=?, last_error=? "
            "WHERE discovered_id=?", (status, stamp, stamp, str(error or "")[:500], candidate_id))
        conn.commit()
    if status == "META_VERIFIED" and rescore:
        store.rescore_all()
    # Keep the run monitor's per-country counts live during Stage 2.
    if job_id:
        try:
            vjob = job_store.get(job_id)
            params0 = (vjob or {}).get("params") or {}
            disc_job_id = str(params0.get("discovery_job_id") or "")
            if not disc_job_id and str((vjob or {}).get("kind") or "") == "discovery":
                disc_job_id = str(job_id or "")
            if disc_job_id:
                disc_job = job_store.get(disc_job_id)
                params = dict((disc_job or {}).get("params") or {})
                by_country = dict(params.get("by_country") or {})
                code = str((candidate or {}).get("country") or "").upper()[:2]
                if not code:
                    cid = str(candidate_id or "")
                    try:
                        code = str((get_candidate(cid) or {}).get("country") or "").upper()[:2]
                    except Exception:
                        code = ""
                if code:
                    row = by_country.setdefault(code, {"done": 0, "total": 0, "verified": 0})
                    row["done"] = int(row.get("done") or 0) + 1
                    if status == "META_VERIFIED":
                        row["verified"] = int(row.get("verified") or 0) + 1
                    job_store.update_params(disc_job_id, {"by_country": by_country})
        except Exception:
            pass


def _upsert_verified_meta(conn, meta_row: dict, candidate: dict, stamp: str) -> None:
    """Ensure the matched Meta record exists in ``ads`` for the detail page/exports."""
    ad_id = str(meta_row.get("meta_ad_id") or meta_row.get("source_ad_id") or "")
    if not ad_id:
        return
    existing = conn.execute("SELECT 1 FROM ads WHERE ad_archive_id=?", (ad_id,)).fetchone()
    if existing:
        conn.execute("UPDATE ads SET verification_state='DIRECT_META_VERIFIED', verification_status='DIRECT_META_VERIFIED', "
                     " verified_at=?, updated_at=? WHERE ad_archive_id=?", (stamp, stamp, ad_id))
        return
    platforms = meta_row.get("publisher_platforms") or []
    conn.execute(
        "INSERT OR IGNORE INTO ads (ad_archive_id, page_id, page_name, country, meta_ad_library_url, start_date, "
        " last_seen_date, days_active, publisher_platforms, ad_body, ad_title, cta_text, landing_url, display_format, "
        " snapshot_url, duplicate_count, verification_status, verified_at, source, shopify_domain, shopify_detected, "
        " ad_scale_score, raw_json, media_url, media_type, verification_state, ingested_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ad_id, str(meta_row.get("page_id") or ""), str(meta_row.get("advertiser") or ""),
         str(meta_row.get("country") or candidate.get("country") or ""),
         f"https://www.facebook.com/ads/library/?id={ad_id}",
         str(meta_row.get("published_at") or ""), dt.date.today().isoformat(),
         int(meta_row["days_active"]) if str(meta_row.get("days_active") or "").isdigit() else None,
         json.dumps([str(item) for item in platforms]), str(meta_row.get("ad_text") or "")[:4000],
         str(meta_row.get("headline") or "")[:300], str(meta_row.get("cta") or "")[:120],
         str(meta_row.get("landing_url") or "")[:1000], str(meta_row.get("format") or "")[:80], "",
         1, "DIRECT_META_VERIFIED", stamp, "meta_ad_library_graphql", "", 0, 0,
         json.dumps(meta_row.get("raw") or {})[:20000], str(meta_row.get("media_url") or "")[:1000],
         "video" if str(meta_row.get("format") or "").upper() == "VIDEO" else "image",
         "DIRECT_META_VERIFIED", stamp, stamp))


# ---------------------------------------------------------------- providers
def providers() -> dict:
    schema_multi.init_multi_db()
    out = []
    with store.session() as conn:
        for connector in catalog.registry().values():
            info = connector.info()
            row = conn.execute("SELECT * FROM source_providers WHERE provider_id=?",
                               (info.provider_id,)).fetchone()
            counts = conn.execute(
                "SELECT COUNT(*) total, SUM(CASE WHEN verification_status='META_VERIFIED' THEN 1 ELSE 0 END) verified "
                "FROM discovered_ads WHERE source=?", (info.provider_id,)).fetchone()
            last_run = conn.execute(
                "SELECT ended, message FROM jobs WHERE kind='discovery' AND params LIKE ? "
                "ORDER BY started DESC LIMIT 1", (f"%{info.provider_id}%",)).fetchone()
            out.append({
                "id": info.provider_id, "name": info.name, "kind": info.kind,
                "status": info.status, "status_label": {
                    AVAILABLE: "Available", NOT_CONFIGURED: "Not configured",
                    APPROVAL_REQUIRED: "Approval required", UNAVAILABLE: "Temporarily unavailable",
                }.get(info.status, info.status),
                "tone": {"AVAILABLE": "ok", "NOT_CONFIGURED": "neutral",
                         "APPROVAL_REQUIRED": "warn", "UNAVAILABLE": "bad"}.get(info.status, "neutral"),
                "notes": info.notes, "access_method": info.access_method,
                "capabilities": list(info.capabilities), "countries": info.countries,
                "docs_url": info.docs_url, "rate_limit": info.rate_limit,
                "requires_credentials": info.requires_credentials,
                "requires_approval": info.requires_approval,
                "last_success": (dict(row).get("last_success") if row else "") or "",
                "last_error": (dict(row).get("last_error") if row else "") or "",
                "last_run": dict(last_run) if last_run else None,
                "discovered": int(counts["total"] or 0) if counts else 0,
                "verified": int(counts["verified"] or 0) if counts else 0,
            })
    return {"providers": out, "backend": workflows.backend_name(),
            "ai": ai.status()}


def throughput() -> dict:
    """Live capacity view. No provider total, no secret, only this workspace."""
    schema_multi.init_multi_db()
    now = dt.datetime.now()
    fifteen = (now - dt.timedelta(minutes=15)).isoformat(timespec="seconds")
    hour = (now - dt.timedelta(hours=1)).isoformat(timespec="seconds")
    with store.session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) total, "
            " SUM(CASE WHEN collected_at >= ? THEN 1 ELSE 0 END) last15, "
            " SUM(CASE WHEN collected_at >= ? THEN 1 ELSE 0 END) last60, "
            " MIN(collected_at) first_at, MAX(collected_at) last_at "
            "FROM discovered_ads", (fifteen, hour)).fetchone()
    queue = queue_counts()
    state = service().state()
    last15 = int(row["last15"] or 0) if row else 0
    return {
        "ads_per_minute": round(last15 / 15.0, 1),
        "window_minutes": 15,
        "ads_last_hour": int(row["last60"] or 0) if row else 0,
        "ads_total": int(row["total"] or 0) if row else 0,
        "first_seen": (row["first_at"] if row else "") or "",
        "last_seen": (row["last_at"] if row else "") or "",
        "queue_depth": int(queue.get("pending") or 0),
        "failed": int(queue.get("failed") or 0),
        "verify_concurrency": int(intel_config.VERIFY_CONCURRENCY),
        "discovery_running": bool(state.get("discovery_running")),
        "verification_running": bool(state.get("verification_running")),
        "proxy": intel_config.proxy_public(),
        "proxy_mode": intel_config.proxy_mode_label(),
    }


def dashboard_extra() -> dict:
    schema_multi.init_multi_db()
    days = 30
    since = (dt.date.today() - dt.timedelta(days=days - 1)).isoformat()
    with store.session() as conn:
        totals = conn.execute(
            "SELECT COUNT(*) total, "
            " SUM(CASE WHEN verification_status='META_VERIFIED' THEN 1 ELSE 0 END) verified, "
            " SUM(CASE WHEN verification_status IN ('PENDING','PROCESSING','NEEDS_RE_VERIFICATION') THEN 1 ELSE 0 END) pending, "
            " SUM(CASE WHEN verification_status IN ('VERIFICATION_FAILED','SOURCE_UNAVAILABLE','RATE_LIMITED') THEN 1 ELSE 0 END) failed, "
            " SUM(CASE WHEN verification_status='UNMATCHED' THEN 1 ELSE 0 END) unmatched, "
            " SUM(CASE WHEN verification_status IN ('MATCH_CANDIDATE','REVIEW_REQUIRED') THEN 1 ELSE 0 END) review, "
            " COUNT(DISTINCT source) sources, MAX(collected_at) last_collected, MAX(verified_at) last_verified "
            "FROM discovered_ads").fetchone()
        per_source = [{"source": row["source"], "count": int(row["n"] or 0),
                       "verified": int(row["v"] or 0)} for row in conn.execute(
            "SELECT source, COUNT(*) n, SUM(CASE WHEN verification_status='META_VERIFIED' THEN 1 ELSE 0 END) v "
            "FROM discovered_ads GROUP BY 1 ORDER BY n DESC")]
        status_rows = [{"value": row["verification_status"],
                        "label": STATUS_LABELS.get(row["verification_status"], row["verification_status"]),
                        "tone": STATUS_TONES.get(row["verification_status"], "warn"),
                        "count": int(row["n"] or 0)} for row in conn.execute(
            "SELECT verification_status, COUNT(*) n FROM discovered_ads GROUP BY 1 ORDER BY n DESC")]
        daily = {row["d"]: int(row["n"] or 0) for row in conn.execute(
            "SELECT substr(collected_at,1,10) d, COUNT(*) n FROM discovered_ads WHERE collected_at >= ? "
            "GROUP BY 1", (since,))}
        verified_daily = {row["d"]: int(row["n"] or 0) for row in conn.execute(
            "SELECT substr(verified_at,1,10) d, COUNT(*) n FROM discovered_ads WHERE verified_at >= ? "
            "GROUP BY 1", (since,))}
        countries = [{"value": row["country"], "count": int(row["n"] or 0)} for row in conn.execute(
            "SELECT country, COUNT(*) n FROM discovered_ads WHERE country != '' GROUP BY 1 "
            "ORDER BY n DESC LIMIT 10")]
    series = []
    for offset in range(days - 1, -1, -1):
        day = (dt.date.today() - dt.timedelta(days=offset)).isoformat()
        series.append({"date": day, "discovered": daily.get(day, 0), "verified": verified_daily.get(day, 0)})
    totals = dict(totals)
    return {
        "discovery": {
            "total": int(totals.get("total") or 0),
            "verified": int(totals.get("verified") or 0),
            "pending": int(totals.get("pending") or 0),
            "failed": int(totals.get("failed") or 0),
            "unmatched": int(totals.get("unmatched") or 0),
            "review": int(totals.get("review") or 0),
            "sources": int(totals.get("sources") or 0),
            "last_collected": totals.get("last_collected") or "",
            "last_verified": totals.get("last_verified") or "",
            "series": series,
            "status_counts": status_rows,
            "source_stats": per_source,
            "countries": countries,
        },
        "queue": queue_counts(),
        "providers": providers(),
        "throughput": throughput(),
    }


# ---------------------------------------------------------------- service
class DiscoveryService:
    """Independent Stage 1 and Stage 2 workers."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.discovery_thread: Optional[threading.Thread] = None
        self.verification_thread: Optional[threading.Thread] = None
        self.discovery_job = ""
        self.verification_job = ""
        self.discovery_stop = threading.Event()
        self.verification_stop = threading.Event()
        self.last_error = ""

    def running_discovery(self) -> bool:
        return bool(self.discovery_thread and self.discovery_thread.is_alive())

    def running_verification(self) -> bool:
        return bool(self.verification_thread and self.verification_thread.is_alive())

    def state(self) -> dict:
        return {
            "discovery_running": self.running_discovery(),
            "verification_running": self.running_verification(),
            "discovery_job": self.discovery_job,
            "verification_job": self.verification_job,
            "backend": workflows.backend_name(),
            "last_error": self.last_error,
        }

    def stop(self, stage: str = "all") -> bool:
        stopped = False
        if stage in ("all", "discovery") and self.running_discovery():
            self.discovery_stop.set()
            stopped = True
        if stage in ("all", "verification") and self.running_verification():
            self.verification_stop.set()
            stopped = True
        return stopped

    def start_discovery(self, payload: dict) -> tuple[Optional[str], str]:
        params, errors = validate_request(payload)
        if errors or params is None:
            return None, errors[0] if errors else "Invalid discovery request."
        with self.lock:
            if self.running_discovery():
                return None, "A discovery job is already running."
            job_id = job_store.create("discovery", params)
            from . import reports

            try:
                execution_id = reports.create_execution(job_id, params)
                params = {**params, "execution_id": execution_id}
            except Exception as exc:  # noqa: BLE001 - discovery must not stop for reporting
                self.last_error = f"Execution record failed: {type(exc).__name__}: {exc}"
            self.discovery_stop.clear()
            self.discovery_job = job_id
            job_store.progress(job_id, status="running", current="validate", progress_total=1)
            self.discovery_thread = threading.Thread(
                target=self._run_discovery, args=(job_id, params), daemon=True, name="discovery-worker")
            self.discovery_thread.start()
        return job_id, ""

    def _run_discovery(self, job_id: str, params: dict) -> None:
        try:
            schema_multi.event("discovery_started", f"Discovery {job_id}", params)
            workflows.run_discovery(job_id, params)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            job_store.log(job_id, f"Discovery failed: {self.last_error}", "error")
            job_store.finish(job_id, "failed", error=self.last_error,
                             message="Discovery failed before it could finish.")
        finally:
            self.discovery_job = ""
            self._chain_stage_two(job_id, params)

    def _chain_stage_two(self, job_id: str, params: dict) -> None:
        """Start Stage 2 as soon as Stage 1 stored its candidates."""
        params_now = (job_store.get(job_id) or {}).get("params") or {}
        if str(params_now.get("mode") or "scan").lower() == "estimate":
            job_store.log(job_id, "Stage 2 skipped: estimate mode is a dry-run count preview.")
            return
        if not intel_config.AUTO_VERIFY:
            job_store.log(job_id, "Stage 2 skipped: automatic verification is off.", "warn")
            return
        ids = unverified_ids(candidate_ids_for_job(job_id))
        if not ids:
            job_store.log(job_id, "Stage 2 skipped: Stage 1 stored no unverified candidate.", "warn")
            return
        job_store.log(job_id, f"Stage 1 done. Starting Stage 2 for {len(ids)} candidate(s).")
        verification_job, error = self.start_queue_verification(
            ids=ids, limit=len(ids), execution_id=str(params.get("execution_id") or ""),
            discovery_job_id=job_id)
        if error:
            job_store.log(job_id, f"Stage 2 did not start: {error}", "error")

    def start_queue_verification(self, ids: Optional[list[str]] = None,
                                 limit: int = 10, execution_id: str = "",
                                 discovery_job_id: str = "") -> tuple[Optional[str], str]:
        with self.lock:
            if self.running_verification():
                return None, "A verification job is already running."
            candidates = claim_queue(ids=ids, limit=limit)
            if not candidates:
                return None, "No candidate is queued for verification."
            job_id = job_store.create("queue_verify", {
                "candidate_ids": [item["id"] for item in candidates],
                "scope": "selected" if ids else "pending",
                "limit": limit,
                "execution_id": execution_id,
                "discovery_job_id": discovery_job_id,
                "stage": 2,
            })
            self.verification_stop.clear()
            self.verification_job = job_id
            job_store.progress(job_id, status="running", current="matching",
                               progress_total=len(candidates), progress_done=0)
            self.verification_thread = threading.Thread(
                target=self._run_verification, args=(job_id, candidates), daemon=True,
                name="verification-worker")
            self.verification_thread.start()
        return job_id, ""

    def _run_verification(self, job_id: str, candidates: list[dict]) -> None:
        """Stage 2: one browser session, bounded concurrency, direct proof."""
        from .meta_verifier import verify_candidates

        total = len(candidates)
        job = job_store.get(job_id) or {}
        execution_id = str((job.get("params") or {}).get("execution_id") or "")
        try:
            def progress(done: int, count: int, label: str) -> None:
                job_store.progress(job_id, current=str(label)[:120], progress_done=done - 1,
                                   progress_total=count)
                if done % 10 == 0 or done == count:
                    job_store.log(job_id, f"Stage 2: {done} of {count} candidate(s) checked.")

            job_store.log(job_id, f"Stage 2 started for {total} candidate(s) "
                                  f"(concurrency {intel_config.VERIFY_CONCURRENCY}).")
            result = verify_candidates(
                [str(candidate["id"]) for candidate in candidates],
                concurrency=intel_config.VERIFY_CONCURRENCY, job_id=job_id,
                log=lambda text: job_store.log(job_id, text), progress=progress)
            verified = int(result.get("verified") or 0)
            ended = int(result.get("ended") or 0)
            failed = int(result.get("failed") or 0) + int(result.get("not_found") or 0)
            deferred = int(result.get("deferred") or 0)
            checked = int(result.get("checked") or 0)
            job_store.finish(job_id, "completed",
                             message=(f"Stage 2 done in {result.get('duration')} s: {verified} verified, "
                                      f"{ended} ended on Meta, {failed} without a match, "
                                      f"{deferred} deferred and queued."),
                             records_verified=verified, verification_failed=failed,
                             progress_done=checked or total, progress_total=total)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            job_store.log(job_id, f"Stage 2 failed: {self.last_error}", "error")
            job_store.finish(job_id, "failed", error=self.last_error,
                             message="Stage 2 failed; queued candidates remain retryable.")
        finally:
            try:
                from . import reports

                if execution_id:
                    ids = reports._execution_candidate_ids(reports.get_execution(execution_id) or {})
                    stats = reports._candidate_stats(ids)
                    total = int(stats.get("total") or 0)
                    checked = int(stats.get("checked") or 0)
                    pending = int(stats.get("pending") or 0)
                    if total and checked >= total and pending == 0:
                        reports.set_execution_status(execution_id, reports.COMPLETE)
                    reports.invalidate_snapshot(execution_id)
            except Exception:
                pass
            self.verification_job = ""

    def recover(self) -> int:
        """A restart must not leave queue rows stuck in PROCESSING."""
        schema_multi.init_multi_db()
        stamp = _now()
        with store.session() as conn:
            cursor = conn.execute(
                "UPDATE verification_queue SET status='PENDING', last_error=?, updated_at=? "
                "WHERE status='PROCESSING'",
                ("Interrupted by server restart; queued again.", stamp))
            conn.commit()
            count = max(0, cursor.rowcount)
        if count:
            schema_multi.event("queue_recovered", f"{count} candidate(s) requeued after restart")
        return count


SERVICE: Optional[DiscoveryService] = None


def service() -> DiscoveryService:
    global SERVICE
    if SERVICE is None:
        SERVICE = DiscoveryService()
    return SERVICE


# ---------------------------------------------------------------- exports
EXPORT_FIELDS = {
    "verified": (
        ("meta_ad_id", "Meta Ad ID"), ("page_id", "Page ID"), ("page_name", "Advertiser"),
        ("country", "Country"), ("display_format", "Format"), ("publisher_platforms", "Meta placements"),
        ("start_date", "First Seen"), ("last_seen_date", "Last Seen"), ("verified_at", "Meta Verified At"),
        ("discovery_source", "Discovery Source"), ("match_confidence", "Match Confidence"),
        ("ad_title", "Headline"), ("ad_body", "Ad Copy"), ("cta_text", "CTA"),
        ("landing_url", "Landing URL"), ("domain", "Landing Domain"),
        ("meta_ad_library_url", "Meta Proof URL"), ("original_source_url", "Original Source URL"),
    ),
    "candidates": (
        ("id", "Candidate ID"), ("source", "Source"), ("source_ad_id", "Source Ad ID"),
        ("advertiser", "Advertiser"), ("country", "Country"), ("format", "Format"),
        ("verification_status", "Verification Status"), ("confidence", "Confidence"),
        ("meta_ad_id", "Matched Meta Ad ID"), ("collected_at", "Collected At"),
        ("published_at", "Published"), ("landing_url", "Landing URL"), ("source_url", "Source URL"),
        ("ad_text", "Ad Copy"),
    ),
    "evidence": (
        ("discovered_id", "Candidate ID"), ("meta_ad_id", "Meta Ad ID"), ("checked_at", "Checked At"),
        ("status", "Outcome"), ("method", "Method"), ("response_status", "Response"),
        ("signals", "Signals"), ("comparison", "Comparison"), ("error", "Error"), ("job_id", "Job"),
    ),
}


def _flat(value: Any) -> str:
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)


def export_dataset(dataset: str, filters: Optional[dict] = None) -> list[dict]:
    dataset = str(dataset or "verified").lower()
    filters = dict(filters or {})
    if dataset == "verified":
        rows: list[dict] = []
        offset = 0
        while True:
            page = verified_library({**filters, "limit": 200, "offset": offset})
            for item in page["ads"]:
                rows.append({
                    **item,
                    "original_source_url": item.get("source_url") or "",
                })
            offset += 200
            if offset >= page["total"] or not page["ads"]:
                break
        return rows
    if dataset == "candidates":
        page = list_candidates({**filters, "limit": 200, "offset": int(filters.get("offset") or 0)})
        return page["candidates"]
    if dataset == "evidence":
        with store.session() as conn:
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM verification_evidence ORDER BY checked_at DESC LIMIT 5000")]
        return rows
    if dataset == "jobs":
        return job_store.list_jobs(limit=200)["jobs"]
    raise ValueError(f"Unknown export dataset: {dataset}")


def export_csv(dataset: str, filters: Optional[dict] = None) -> str:
    dataset = str(dataset or "verified").lower()
    rows = export_dataset(dataset, filters)
    fields = EXPORT_FIELDS.get(dataset, EXPORT_FIELDS["candidates"])
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([label for _key, label in fields])
    for row in rows:
        writer.writerow([_flat(row.get(key)) for key, _label in fields])
    return buffer.getvalue()


def export_json(dataset: str, filters: Optional[dict] = None) -> str:
    dataset = str(dataset or "verified").lower()
    rows = export_dataset(dataset, filters)
    notice = {
        "verified": "Only Meta-verified advertisements.",
        "candidates": "Unverified discovery candidates, including sources other than Meta.",
        "evidence": "Verification evidence ledger.",
        "jobs": "Discovery and verification job history.",
    }.get(dataset, "")
    return json.dumps({
        "generated_at": _now(),
        "dataset": dataset,
        "notice": notice,
        "total": len(rows),
        "filters": {key: value for key, value in (filters or {}).items() if value not in ("", None, "all")},
        "rows": [{key: _flat(row.get(key)) for key, _label in EXPORT_FIELDS.get(dataset, ())} for row in rows],
    }, indent=2, ensure_ascii=False)


def export_filename(dataset: str, extension: str) -> str:
    return (f"ad-intelligence-{dataset}-{dt.datetime.now().strftime('%Y%m%d-%H%M')}."
            f"{extension}")
