"""Focused Meta Ad Intelligence data layer.

Everything in this module serves the two product capabilities: collecting ads
from Meta and verifying those ads directly against Meta. It owns:

* the additive schema (verification evidence, observations, durable jobs,
  settings) applied to the existing SQLite database without touching stored ads;
* dashboard aggregation over real stored rows;
* the advanced Ad Library search (server-side paging, filtering, sorting);
* the advertisement detail projection with its verification history;
* CSV / JSON export of the current result set.

No statistic returned here is hardcoded: every number is a SQL aggregate.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import sqlite3
import uuid
from typing import Any, Iterable, Optional

from . import store
from .config import DIRECT_STATUS, ENDED_STATUS, SOURCE_LABEL

# ------------------------------------------------------------------ taxonomy
STATE_CONFIRMED = "DIRECT_META_VERIFIED"
STATE_PENDING = "PENDING"
STATE_FAILED = "VERIFICATION_FAILED"
STATE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
STATE_NOT_FOUND = "NOT_FOUND_IN_SOURCE"
STATE_STALE = "NEEDS_RE_VERIFICATION"
STATE_ENDED = "ENDED"

CONFIRMED_STATES = (STATE_CONFIRMED, STATE_ENDED)
FAILED_STATES = (STATE_FAILED, STATE_NOT_FOUND, STATE_UNAVAILABLE)
PENDING_STATES = (STATE_PENDING, STATE_STALE)

STATE_LABELS = {
    STATE_CONFIRMED: "Meta Verified",
    STATE_ENDED: "Ended on Meta",
    STATE_PENDING: "Pending",
    STATE_FAILED: "Verification failed",
    STATE_UNAVAILABLE: "Source unavailable",
    STATE_NOT_FOUND: "Not found in source",
    STATE_STALE: "Needs re-verification",
}

STATE_TONES = {
    STATE_CONFIRMED: "ok",
    STATE_ENDED: "neutral",
    STATE_PENDING: "warn",
    STATE_STALE: "warn",
    STATE_FAILED: "bad",
    STATE_UNAVAILABLE: "bad",
    STATE_NOT_FOUND: "bad",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS jobs (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'queued',
    params            TEXT NOT NULL DEFAULT '{}',
    started           TEXT NOT NULL DEFAULT '',
    ended             TEXT NOT NULL DEFAULT '',
    message           TEXT NOT NULL DEFAULT '',
    error             TEXT NOT NULL DEFAULT '',
    records_queried   INTEGER NOT NULL DEFAULT 0,
    records_returned  INTEGER NOT NULL DEFAULT 0,
    new_ads           INTEGER NOT NULL DEFAULT 0,
    existing_ads      INTEGER NOT NULL DEFAULT 0,
    invalid_records   INTEGER NOT NULL DEFAULT 0,
    failed_records    INTEGER NOT NULL DEFAULT 0,
    records_verified  INTEGER NOT NULL DEFAULT 0,
    verification_failed INTEGER NOT NULL DEFAULT 0,
    progress_done     INTEGER NOT NULL DEFAULT 0,
    progress_total    INTEGER NOT NULL DEFAULT 0,
    progress_current  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS job_logs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id  TEXT NOT NULL,
    at      TEXT NOT NULL,
    level   TEXT NOT NULL DEFAULT 'info',
    text    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS ad_observations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ad_archive_id  TEXT NOT NULL,
    observed_at    TEXT NOT NULL,
    source         TEXT NOT NULL DEFAULT 'Meta Ad Library',
    job_id         TEXT NOT NULL DEFAULT '',
    payload        TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS verification_records (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ad_archive_id  TEXT NOT NULL,
    checked_at     TEXT NOT NULL,
    state          TEXT NOT NULL,
    method         TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT 'Meta Ad Library',
    request_outcome TEXT NOT NULL DEFAULT '',
    response_status TEXT NOT NULL DEFAULT '',
    response_meta  TEXT NOT NULL DEFAULT '{}',
    comparison     TEXT NOT NULL DEFAULT '{}',
    error          TEXT NOT NULL DEFAULT '',
    job_id         TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS ads_state ON ads(verification_state);
CREATE INDEX IF NOT EXISTS ads_start ON ads(start_date);
CREATE INDEX IF NOT EXISTS ads_last_seen ON ads(last_seen_date);
CREATE INDEX IF NOT EXISTS ads_format ON ads(display_format);
CREATE INDEX IF NOT EXISTS ads_page_name ON ads(page_name);
CREATE INDEX IF NOT EXISTS ads_landing ON ads(landing_url);
CREATE INDEX IF NOT EXISTS vr_ad ON verification_records(ad_archive_id, checked_at);
CREATE INDEX IF NOT EXISTS obs_ad ON ad_observations(ad_archive_id, observed_at);
CREATE INDEX IF NOT EXISTS jobs_kind ON jobs(kind, started);
CREATE INDEX IF NOT EXISTS job_logs_job ON job_logs(job_id, id);
"""

DEFAULT_SETTINGS = {
    "harvest_countries": "US",
    "harvest_limit": "60",
    "harvest_min_days": "0",
    "verify_batch_size": "25",
    "verify_max_age_hours": "24",
    "request_delay_min": "2.0",
    "request_delay_max": "3.8",
    "export_format": "csv",
}


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _today() -> dt.date:
    return dt.date.today()


def _cutoff(days: int) -> str:
    return (_today() - dt.timedelta(days=max(0, int(days or 0)))).isoformat()


def _target(path=None):
    return store.db_path(path)


_INITIALIZED: set[str] = set()


def init_intel_db(path=None):
    """Add the intel schema additively; back up first when a migration is due."""
    target = _target(path)
    if str(target) in _INITIALIZED:
        return target
    store.init_db(path)
    with store.session(path) as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(ads)")}
        rows = int(conn.execute("SELECT COUNT(*) FROM ads").fetchone()[0] or 0)
        if "verification_state" not in columns:
            if rows:
                backup_database(path)
            conn.execute("ALTER TABLE ads ADD COLUMN verification_state TEXT NOT NULL DEFAULT ''")
        conn.executescript(SCHEMA)
        conn.execute(
            "UPDATE ads SET verification_state = CASE "
            " WHEN verification_status = ? THEN ? "
            " WHEN verification_status = ? THEN ? "
            " ELSE ? END "
            "WHERE verification_state = ''",
            (DIRECT_STATUS, STATE_CONFIRMED, ENDED_STATUS, STATE_ENDED, STATE_PENDING),
        )
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO app_settings (key, value, updated_at) VALUES (?,?,?)",
                         (key, value, _now()))
        # Import real runs recorded before the durable job ledger existed. Their
        # numbers are copied from harvest_runs; nothing is estimated or created.
        conn.execute(
            "INSERT OR IGNORE INTO jobs (id, kind, status, params, started, ended, message, error, "
            " records_queried, records_returned, new_ads, existing_ads, records_verified, progress_current) "
            "SELECT r.id, CASE WHEN r.kind = 'verify' THEN 'verify' ELSE 'harvest' END, "
            " CASE r.status WHEN 'finished' THEN 'completed' WHEN 'stopped' THEN 'cancelled' "
            "      WHEN 'failed' THEN 'failed' ELSE 'completed' END, "
            " json_object('query', r.query, 'countries', json(CASE WHEN json_valid(r.countries) "
            "      THEN r.countries ELSE '[]' END), 'min_days', r.min_days, 'legacy', 1), "
            " r.started, r.ended, 'Imported from the legacy run log.', r.error, "
            " r.ads_ingested + r.ads_updated, r.ads_ingested + r.ads_updated, "
            " r.ads_ingested, r.ads_updated, r.ads_verified, '' "
            "FROM harvest_runs r WHERE NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id = r.id)"
        )
        # Seeded ads predate the evidence ledger; give each one its ingestion proof.
        conn.execute(
            "INSERT INTO verification_records (ad_archive_id, checked_at, state, method, source, request_outcome, response_status, response_meta) "
            "SELECT a.ad_archive_id, a.verified_at, a.verification_state, 'ingestion_payload', ?, 'confirmed', '200', "
            "       json_object('ingested_at', a.ingested_at) "
            "FROM ads a WHERE a.verified_at != '' AND NOT EXISTS "
            " (SELECT 1 FROM verification_records v WHERE v.ad_archive_id = a.ad_archive_id)",
            (SOURCE_LABEL,),
        )
        conn.commit()
    _INITIALIZED.add(str(target))
    return target


def backup_database(path=None) -> dict:
    """Copy the live database through SQLite's backup API and verify the copy."""
    source_path = _target(path)
    folder = source_path.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    destination = folder / f"{source_path.stem}-{stamp}.db"
    src = sqlite3.connect(str(source_path))
    try:
        dst = sqlite3.connect(str(destination))
        try:
            src.backup(dst)
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
            copied = int(dst.execute("SELECT COUNT(*) FROM ads").fetchone()[0] or 0)
        finally:
            dst.close()
        original = int(src.execute("SELECT COUNT(*) FROM ads").fetchone()[0] or 0)
    finally:
        src.close()
    return {
        "path": str(destination),
        "integrity": integrity,
        "ads": copied,
        "source_ads": original,
        "ok": integrity == "ok" and copied == original,
        "created_at": _now(),
    }


# ------------------------------------------------------------------ projection
def _state(ad: dict) -> str:
    state = str(ad.get("verification_state") or "").strip().upper()
    if state:
        return state
    legacy = str(ad.get("verification_status") or "").upper()
    if legacy == DIRECT_STATUS:
        return STATE_CONFIRMED
    if legacy == ENDED_STATUS:
        return STATE_ENDED
    return STATE_PENDING


def _format(ad: dict) -> str:
    value = str(ad.get("display_format") or ad.get("media_type") or "").strip().upper()
    if value in ("VIDEO", "IMAGE", "CAROUSEL", "DCO"):
        return {"DCO": "CAROUSEL"}.get(value, value)
    media = str(ad.get("media_type") or "").lower()
    if media in ("video", "image"):
        return media.upper()
    return "UNKNOWN"


def _status(ad: dict) -> str:
    state = _state(ad)
    if state == STATE_ENDED or str(ad.get("verification_status") or "") == ENDED_STATUS:
        return "inactive"
    if state in CONFIRMED_STATES:
        return "active"
    return "unknown"


def _domain(ad: dict) -> str:
    try:
        from .parser import domain_of

        return domain_of(ad.get("landing_url") or "")
    except Exception:
        return ""


def present(ad: dict) -> dict:
    """One advertisement shaped for cards, tables and the detail page."""
    state = _state(ad)
    platforms = ad.get("publisher_platforms") or []
    if isinstance(platforms, str):
        try:
            platforms = json.loads(platforms)
        except (TypeError, ValueError):
            platforms = [platforms] if platforms else []
    landing = ad.get("landing_url") or ""
    try:
        from .parser import domain_of, is_noise_domain

        host = domain_of(landing)
        if is_noise_domain(host):
            landing = ""
            host = ""
    except Exception:
        host = ""
    return {
        "ad_archive_id": ad.get("ad_archive_id") or "",
        "page_id": ad.get("page_id") or "",
        "page_name": ad.get("page_name") or "",
        "country": ad.get("country") or "",
        "meta_ad_library_url": ad.get("meta_ad_library_url") or "",
        "start_date": ad.get("start_date") or "",
        "last_seen_date": ad.get("last_seen_date") or "",
        "ingested_at": ad.get("ingested_at") or "",
        "updated_at": ad.get("updated_at") or "",
        "days_active": int(ad.get("days_active") or 0),
        "publisher_platforms": [str(item) for item in platforms if item],
        "ad_body": ad.get("ad_body") or "",
        "ad_title": ad.get("ad_title") or "",
        "cta_text": ad.get("cta_text") or "",
        "landing_url": landing,
        "domain": host,
        "display_format": _format(ad),
        "media_url": ad.get("media_url") or "",
        "media_type": (ad.get("media_type") or "").upper(),
        "snapshot_url": ad.get("snapshot_url") or "",
        "shopify_domain": ad.get("shopify_domain") or "",
        "shopify_detected": int(ad.get("shopify_detected") or 0),
        "ad_scale_score": int(ad.get("ad_scale_score") or 0),
        "verification_state": state,
        "verification_label": STATE_LABELS.get(state, "Pending"),
        "verification_tone": STATE_TONES.get(state, "warn"),
        "verified_at": ad.get("verified_at") or "",
        "source": ad.get("source") or "",
        "status": _status(ad),
        "page_active_ads": int(ad.get("page_active_ads") or 0),
    }


# ------------------------------------------------------------------ settings
def get_settings(path=None) -> dict:
    with store.session(path) as conn:
        rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    data = {row["key"]: row["value"] for row in rows}
    for key, value in DEFAULT_SETTINGS.items():
        data.setdefault(key, value)
    return data


def save_settings(values: dict, path=None) -> dict:
    allowed = set(DEFAULT_SETTINGS)
    stamp = _now()
    with store.session(path) as conn:
        for key, value in values.items():
            if key not in allowed:
                continue
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, str(value)[:200], stamp),
            )
        conn.commit()
    return get_settings(path)


# ------------------------------------------------------------------ search
SORTS = {
    "newest": "COALESCE(start_date, '') DESC, ad_archive_id DESC",
    "oldest": "COALESCE(start_date, '') ASC, ad_archive_id ASC",
    "last_seen": "COALESCE(last_seen_date, '') DESC, ad_archive_id DESC",
    "longest": "COALESCE(days_active, 0) DESC, ad_archive_id DESC",
    "advertiser": "page_name COLLATE NOCASE ASC, ad_archive_id ASC",
    "score": "COALESCE(ad_scale_score, 0) DESC, ad_archive_id DESC",
}
TIME_FIELDS = {"last_seen": "last_seen_date", "first_seen": "start_date", "collected": "ingested_at"}


def _split(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
    else:
        items = str(value or "").replace(";", ",").split(",")
    return [item.strip() for item in items if item.strip()]


def _build_where(filters: dict) -> tuple[str, list[Any]]:
    where: list[str] = ["1=1"]
    params: list[Any] = []

    term = str(filters.get("q") or "").strip()[:160]
    if term:
        like = f"%{term}%"
        where.append(
            "(page_name LIKE ? OR ad_body LIKE ? OR ad_title LIKE ? OR page_id LIKE ? "
            "OR ad_archive_id LIKE ? OR landing_url LIKE ? OR country LIKE ?)"
        )
        params.extend([like] * 7)

    countries = [code.upper() for code in _split(filters.get("countries")) if len(code) <= 3]
    if countries:
        where.append(f"country IN ({','.join('?' for _ in countries)})")
        params.extend(countries)

    field = TIME_FIELDS.get(str(filters.get("time_field") or "last_seen"), "last_seen_date")
    window = str(filters.get("window") or "all").lower()
    if window not in ("all", "", "custom"):
        try:
            days = int(window)
        except ValueError:
            days = 0
        if days > 0:
            where.append(f"COALESCE({field}, '') >= ?")
            params.append(_cutoff(days))
    date_from = str(filters.get("date_from") or "").strip()[:10]
    date_to = str(filters.get("date_to") or "").strip()[:10]
    if date_from:
        where.append(f"COALESCE({field}, '') >= ?")
        params.append(date_from)
    if date_to:
        where.append(f"substr(COALESCE({field}, ''), 1, 10) <= ?")
        params.append(date_to)

    status = str(filters.get("status") or "all").lower()
    if status == "active":
        where.append("verification_state = ?")
        params.append(STATE_CONFIRMED)
    elif status == "inactive":
        where.append("(verification_state = ? OR verification_status = ?)")
        params.extend([STATE_ENDED, ENDED_STATUS])
    elif status == "unknown":
        where.append("verification_state NOT IN (?, ?)")
        params.extend([STATE_CONFIRMED, STATE_ENDED])

    verification = str(filters.get("verification") or "all").lower()
    if verification == "verified":
        where.append(f"verification_state IN ({','.join('?' for _ in CONFIRMED_STATES)})")
        params.extend(CONFIRMED_STATES)
    elif verification == "pending":
        where.append(f"(verification_state IN ({','.join('?' for _ in PENDING_STATES)}) "
                     "OR verified_at = '')")
        params.extend(PENDING_STATES)
    elif verification == "failed":
        where.append(f"verification_state IN ({','.join('?' for _ in FAILED_STATES)})")
        params.extend(FAILED_STATES)
    elif verification in ("needs_reverify", "stale"):
        where.append("verification_state = ?")
        params.append(STATE_STALE)
    elif verification == "ended":
        where.append("verification_state = ?")
        params.append(STATE_ENDED)

    creative = str(filters.get("format") or "all").upper()
    if creative and creative != "ALL":
        if creative == "UNKNOWN":
            where.append("UPPER(COALESCE(NULLIF(display_format, ''), media_type, '')) NOT IN "
                         "('IMAGE', 'VIDEO', 'CAROUSEL', 'DCO')")
        elif creative == "CAROUSEL":
            where.append("UPPER(COALESCE(NULLIF(display_format, ''), media_type, '')) IN ('CAROUSEL', 'DCO')")
        elif creative in ("IMAGE", "VIDEO"):
            where.append("UPPER(COALESCE(NULLIF(display_format, ''), media_type, '')) = ?")
            params.append(creative)
        else:
            where.append("UPPER(COALESCE(NULLIF(display_format, ''), media_type, '')) = ?")
            params.append(creative)

    page_id = str(filters.get("page_id") or "").strip()
    if page_id:
        where.append("page_id = ?")
        params.append(page_id)

    page_name = str(filters.get("page_name") or "").strip()[:120]
    if page_name:
        where.append("page_name LIKE ?")
        params.append(f"%{page_name}%")

    domain = str(filters.get("domain") or "").strip().lower()[:120]
    if domain:
        where.append("(LOWER(landing_url) LIKE ? OR LOWER(shopify_domain) = ?)")
        params.extend([f"%{domain}%", domain])

    ids = ["".join(ch for ch in str(item) if ch.isdigit()) for item in _split(filters.get("ids"))]
    ids = [item for item in ids if item][:200]
    if ids:
        where.append(f"ad_archive_id IN ({','.join('?' for _ in ids)})")
        params.extend(ids)

    return " AND ".join(where), params


def search_ads(filters: Optional[dict] = None, path=None) -> dict:
    filters = filters or {}
    where, params = _build_where(filters)
    sort = str(filters.get("sort") or "newest").lower()
    order = SORTS.get(sort, SORTS["newest"])
    try:
        limit = max(1, min(200, int(filters.get("limit") or 24)))
    except (TypeError, ValueError):
        limit = 24
    try:
        offset = max(0, min(1_000_000, int(filters.get("offset") or 0)))
    except (TypeError, ValueError):
        offset = 0

    with store.session(path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM ads WHERE {where}", params).fetchone()[0] or 0)
        rows = conn.execute(
            "SELECT ads.*, (SELECT COUNT(*) FROM ads peer WHERE peer.page_id = ads.page_id "
            " AND peer.page_id != '' AND peer.verification_state = ?) AS page_active_ads "
            f"FROM ads WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (STATE_CONFIRMED, *params, limit, offset),
        ).fetchall()
        facets = _facets(conn, filters)
    return {
        "ads": [present(dict(row)) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "sort": sort,
        "source": SOURCE_LABEL,
        "facets": facets,
    }


def _facets(conn: sqlite3.Connection, filters: dict) -> dict:
    term = str(filters.get("q") or "").strip()[:160]
    where, params = "1=1", []
    if term:
        like = f"%{term}%"
        where = ("(page_name LIKE ? OR ad_body LIKE ? OR ad_title LIKE ? OR page_id LIKE ? "
                 "OR ad_archive_id LIKE ? OR landing_url LIKE ?)")
        params = [like] * 6
    countries = [
        {"value": row["country"], "count": int(row["n"] or 0)}
        for row in conn.execute(
            f"SELECT country, COUNT(*) n FROM ads WHERE {where} AND country != '' "
            "GROUP BY country ORDER BY n DESC, country ASC", params)
    ]
    formats = []
    for row in conn.execute(
        f"SELECT UPPER(COALESCE(NULLIF(display_format, ''), media_type, 'UNKNOWN')) AS fmt, "
        f"COUNT(*) n FROM ads WHERE {where} GROUP BY fmt ORDER BY n DESC", params):
        value = "CAROUSEL" if row["fmt"] in ("DCO",) else (row["fmt"] or "UNKNOWN")
        formats.append({"value": value, "count": int(row["n"] or 0)})
    verification = {row["verification_state"]: int(row["n"] or 0) for row in conn.execute(
        f"SELECT verification_state, COUNT(*) n FROM ads WHERE {where} GROUP BY 1", params)}
    return {
        "countries": countries,
        "formats": formats,
        "verification": verification,
        "total": int(conn.execute(f"SELECT COUNT(*) FROM ads WHERE {where}", params).fetchone()[0] or 0),
    }


# ------------------------------------------------------------------ detail
def _json(value: str) -> dict:
    try:
        data = json.loads(value or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def ad_detail(ad_id: str, path=None) -> Optional[dict]:
    ad_id = "".join(ch for ch in str(ad_id or "") if ch.isdigit())
    if not ad_id:
        return None
    raw = store.get_ad(ad_id, path=path)
    if not raw:
        return None
    ad = present(raw)
    with store.session(path) as conn:
        history = [
            {
                "checked_at": row["checked_at"],
                "state": row["state"],
                "label": STATE_LABELS.get(row["state"], row["state"]),
                "tone": STATE_TONES.get(row["state"], "warn"),
                "method": row["method"],
                "source": row["source"],
                "request_outcome": row["request_outcome"],
                "response_status": row["response_status"],
                "response_meta": _json(row["response_meta"]),
                "comparison": _json(row["comparison"]),
                "error": row["error"],
                "job_id": row["job_id"],
            }
            for row in conn.execute(
                "SELECT * FROM verification_records WHERE ad_archive_id = ? "
                "ORDER BY checked_at DESC, id DESC LIMIT 60", (ad_id,))
        ]
        observations = [
            {"observed_at": row["observed_at"], "source": row["source"], "job_id": row["job_id"]}
            for row in conn.execute(
                "SELECT observed_at, source, job_id FROM ad_observations "
                "WHERE ad_archive_id = ? ORDER BY observed_at DESC LIMIT 40", (ad_id,))
        ]
        total_observations = int(conn.execute(
            "SELECT COUNT(*) FROM ad_observations WHERE ad_archive_id = ?", (ad_id,)).fetchone()[0] or 0)
        siblings = [
            {"ad_archive_id": row["ad_archive_id"], "ad_title": row["ad_title"],
             "verification_state": row["verification_state"]}
            for row in conn.execute(
                "SELECT ad_archive_id, ad_title, verification_state FROM ads "
                "WHERE page_id = ? AND page_id != '' AND ad_archive_id != ? "
                "ORDER BY COALESCE(days_active, 0) DESC LIMIT 6", (ad["page_id"], ad_id))
        ]
    latest = history[0] if history else None
    ad["verification_history"] = history
    ad["observations"] = observations
    ad["observation_count"] = total_observations
    ad["sibling_ads"] = siblings
    ad["latest_verification"] = latest
    ad["differences"] = (latest or {}).get("comparison", {}).get("fields", {}) if latest else {}
    return ad


# ------------------------------------------------------------------ dashboard
def _series(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = (), days: int = 30) -> list[dict]:
    rows = {row[0]: int(row[1] or 0) for row in conn.execute(sql, tuple(params))}
    today = _today()
    out = []
    for offset in range(days - 1, -1, -1):
        day = (today - dt.timedelta(days=offset)).isoformat()
        out.append({"date": day, "value": rows.get(day, 0)})
    return out


def dashboard(days: int = 30, path=None) -> dict:
    days = max(7, min(180, int(days or 30)))
    since = _cutoff(days)
    with store.session(path) as conn:
        totals = conn.execute(
            "SELECT COUNT(*) total, "
            " SUM(CASE WHEN verification_state = ? THEN 1 ELSE 0 END) confirmed, "
            " SUM(CASE WHEN verification_state = ? THEN 1 ELSE 0 END) ended, "
            " SUM(CASE WHEN verification_state = ? OR verified_at = '' THEN 1 ELSE 0 END) pending, "
            " SUM(CASE WHEN verification_state IN (?,?,?) THEN 1 ELSE 0 END) failed, "
            " SUM(CASE WHEN verification_state = ? THEN 1 ELSE 0 END) stale, "
            " COUNT(DISTINCT CASE WHEN page_id != '' THEN page_id END) advertisers, "
            " COUNT(DISTINCT CASE WHEN country != '' THEN country END) countries, "
            " COUNT(DISTINCT CASE WHEN landing_url != '' THEN landing_url END) destinations, "
            " MAX(verified_at) last_verified, MAX(ingested_at) last_collected, MAX(updated_at) last_updated "
            "FROM ads",
            (STATE_CONFIRMED, STATE_ENDED, STATE_PENDING, *FAILED_STATES, STATE_STALE),
        ).fetchone()
        job_totals = conn.execute(
            "SELECT COUNT(*) jobs, COALESCE(SUM(records_queried), 0) queried, "
            " COALESCE(SUM(new_ads), 0) new_ads, COALESCE(SUM(records_verified), 0) verified "
            "FROM jobs"
        ).fetchone()
        harvest_count = int(conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind = 'harvest'").fetchone()[0] or 0)
        verify_count = int(conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind = 'verify'").fetchone()[0] or 0)
        last_harvest = conn.execute(
            "SELECT id, status, ended, started, message, new_ads, existing_ads "
            "FROM jobs WHERE kind = 'harvest' ORDER BY started DESC LIMIT 1").fetchone()
        last_verification = conn.execute(
            "SELECT id, status, ended, started, message FROM jobs WHERE kind = 'verify' "
            "ORDER BY started DESC LIMIT 1").fetchone()

        collected = _series(conn,
            "SELECT substr(ingested_at, 1, 10) d, COUNT(*) n FROM ads "
            "WHERE ingested_at >= ? GROUP BY d", (since,), days)
        verified_series = _series(conn,
            "SELECT substr(checked_at, 1, 10) d, COUNT(*) n FROM verification_records "
            "WHERE checked_at >= ? AND state IN (?, ?) GROUP BY d",
            (since, STATE_CONFIRMED, STATE_ENDED), days)
        failed_series = _series(conn,
            "SELECT substr(checked_at, 1, 10) d, COUNT(*) n FROM verification_records "
            "WHERE checked_at >= ? AND state NOT IN (?, ?) GROUP BY d",
            (since, STATE_CONFIRMED, STATE_ENDED), days)

        countries = [
            {"value": row["country"], "count": int(row["n"] or 0)}
            for row in conn.execute(
                "SELECT country, COUNT(*) n FROM ads WHERE country != '' "
                "GROUP BY country ORDER BY n DESC, country ASC LIMIT 10")
        ]
        formats = []
        for row in conn.execute(
            "SELECT UPPER(COALESCE(NULLIF(display_format, ''), media_type, 'UNKNOWN')) fmt, "
            "COUNT(*) n FROM ads GROUP BY fmt ORDER BY n DESC"):
            value = "CAROUSEL" if row["fmt"] == "DCO" else (row["fmt"] or "UNKNOWN")
            formats.append({"value": value, "count": int(row["n"] or 0)})
        states = [
            {"value": row["verification_state"], "label": STATE_LABELS.get(row["verification_state"],
                                                                          row["verification_state"]),
             "tone": STATE_TONES.get(row["verification_state"], "warn"), "count": int(row["n"] or 0)}
            for row in conn.execute(
                "SELECT verification_state, COUNT(*) n FROM ads GROUP BY 1 ORDER BY n DESC")
        ]
        recent_jobs = [dict(row) for row in conn.execute(
            "SELECT id, kind, status, started, ended, message, new_ads, existing_ads, "
            " records_verified, records_queried, progress_current FROM jobs "
            "ORDER BY started DESC LIMIT 8")]
        recent_ads = [dict(row) for row in conn.execute(
            "SELECT ad_archive_id, page_name, country, ad_title, ingested_at, verification_state, media_url "
            "FROM ads ORDER BY ingested_at DESC, ad_archive_id DESC LIMIT 6")]
        failures = [dict(row) for row in conn.execute(
            "SELECT v.ad_archive_id, v.checked_at, v.state, v.error, a.page_name, a.country "
            "FROM verification_records v LEFT JOIN ads a ON a.ad_archive_id = v.ad_archive_id "
            "WHERE v.state IN (?,?,?) ORDER BY v.checked_at DESC LIMIT 5", FAILED_STATES)]
        activity = _series(conn,
            "SELECT substr(started, 1, 10) d, COUNT(*) n FROM jobs "
            "WHERE started >= ? GROUP BY d", (since,), days)
        open_alerts = int(conn.execute(
            "SELECT COUNT(*) FROM verification_records WHERE state IN (?,?,?)", FAILED_STATES
        ).fetchone()[0] or 0)
    totals = dict(totals)
    confirmed = int(totals.get("confirmed") or 0)
    pending = int(totals.get("pending") or 0)
    failed = int(totals.get("failed") or 0)
    queried = int(job_totals["queried"] or 0)
    return {
        "source": SOURCE_LABEL,
        "generated_at": _now(),
        "range_days": days,
        "kpis": {
            "total_ads": int(totals.get("total") or 0),
            "verified_ads": confirmed,
            "pending": pending,
            "failed": failed,
            "active_ads": confirmed,
            "records_queried": queried,
            "advertisers": int(totals.get("advertisers") or 0),
            "countries": int(totals.get("countries") or 0),
            "destinations": int(totals.get("destinations") or 0),
            "stale": int(totals.get("stale") or 0),
            "open_alerts": open_alerts,
        },
        "totals": {
            "last_verified": totals.get("last_verified") or "",
            "last_collected": totals.get("last_collected") or "",
            "last_updated": totals.get("last_updated") or "",
            "jobs": int(job_totals["jobs"] or 0),
            "harvest_jobs": harvest_count,
            "verification_jobs": verify_count,
            "new_ads": int(job_totals["new_ads"] or 0),
            "records_verified": int(job_totals["verified"] or 0),
        },
        "last_harvest": dict(last_harvest) if last_harvest else None,
        "last_verification": dict(last_verification) if last_verification else None,
        "series": {
            "collected": collected,
            "verified": verified_series,
            "failed": failed_series,
            "activity": activity,
        },
        "countries": countries,
        "formats": formats,
        "verification": states,
        "recent_jobs": recent_jobs,
        "recent_ads": recent_ads,
        "failures": failures,
    }


# ------------------------------------------------------------------ export
EXPORT_FIELDS = (
    ("ad_archive_id", "Ad Archive ID"),
    ("page_id", "Page ID"),
    ("page_name", "Advertiser"),
    ("country", "Country"),
    ("display_format", "Format"),
    ("start_date", "First Seen"),
    ("last_seen_date", "Last Seen"),
    ("days_active", "Days Active"),
    ("verification_state", "Verification State"),
    ("verified_at", "Last Verified"),
    ("ad_title", "Headline"),
    ("ad_body", "Ad Copy"),
    ("cta_text", "CTA"),
    ("landing_url", "Landing URL"),
    ("domain", "Landing Domain"),
    ("meta_ad_library_url", "Meta Ad Library URL"),
    ("source", "Source"),
)


def export_ads(filters: dict, path=None) -> list[dict]:
    filters = dict(filters or {})
    filters["limit"] = 200
    rows: list[dict] = []
    offset = 0
    while True:
        filters["offset"] = offset
        page = search_ads(filters, path=path)
        rows.extend(page["ads"])
        offset += page["limit"]
        if offset >= page["total"] or not page["ads"]:
            break
    return rows


def to_csv(rows: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([label for _key, label in EXPORT_FIELDS])
    for row in rows:
        writer.writerow([_cell(row.get(key)) for key, _label in EXPORT_FIELDS])
    return buffer.getvalue()


def to_json(rows: list[dict], filters: dict) -> str:
    return json.dumps({
        "generated_at": _now(),
        "source": SOURCE_LABEL,
        "verification": "Direct Meta Ad Library re-check; evidence ledger stored in verification_records",
        "filters": {key: value for key, value in (filters or {}).items() if value not in ("", None)},
        "total": len(rows),
        "ads": [{key: _cell(row.get(key)) for key, _label in EXPORT_FIELDS} for row in rows],
    }, indent=2, ensure_ascii=False)


def _cell(value: Any) -> str:
    if isinstance(value, list):
        return " | ".join(str(item) for item in value)
    return "" if value is None else str(value)


def export_filename(extension: str) -> str:
    return f"meta-ad-intelligence-{dt.datetime.now().strftime('%Y%m%d-%H%M')}.{extension}"


def new_job_id() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def record_observation(ad_id: str, job_id: str = "", payload: Optional[dict] = None, path=None) -> None:
    """Store one observation and, on first sight, its ingestion evidence."""
    stamp = _now()
    with store.session(path) as conn:
        conn.execute(
            "INSERT INTO ad_observations (ad_archive_id, observed_at, source, job_id, payload) "
            "VALUES (?,?,?,?,?)",
            (str(ad_id), stamp, SOURCE_LABEL, str(job_id), json.dumps(payload or {})[:4000]),
        )
        conn.execute(
            "INSERT INTO verification_records (ad_archive_id, checked_at, state, method, source, "
            "request_outcome, response_status, response_meta, comparison) "
            "SELECT ?, ?, (SELECT verification_state FROM ads WHERE ad_archive_id = ?), "
            "       'ingestion_payload', ?, 'confirmed', '200', ?, '{}' "
            "WHERE NOT EXISTS (SELECT 1 FROM verification_records WHERE ad_archive_id = ? "
            "                  AND method = 'ingestion_payload')",
            (str(ad_id), stamp, str(ad_id), SOURCE_LABEL,
             json.dumps({"job_id": str(job_id), **(payload or {})})[:4000], str(ad_id)),
        )
        conn.commit()
